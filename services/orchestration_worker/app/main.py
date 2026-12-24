from __future__ import annotations
from shared.config import load_service_config
load_service_config("orchestration-worker")
"""
cloudx Orchestration Worker — Auto-Scaling Group Monitor
=========================================================

Background worker service (Phase 6.2) that:
  • Monitors the average CPU of instances in a scaling group
  • Executes scale-out (spawn a VM + register it in the LB pool)
  • Executes scale-in (drain + terminate a VM)
  • Maintains the cooldown hysteresis

Database: cloudx_orchestration
"""


import logging
import os
import time
from datetime import datetime, timedelta, timezone

import requests
from shared import catalog
from shared.internal import internal_headers, on_behalf_headers


log = logging.getLogger("orchestration-worker")

# ── Config ────────────────────────────────────────────────────────────────────
AUTH_API_URL = os.getenv("AUTH_API_URL", "http://auth-api:8000").rstrip("/")

MONITOR_INTERVAL = int(os.getenv("MONITOR_INTERVAL", "30"))  # seconds

logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s [%(name)s] %(levelname)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

def _api_headers() -> dict:
    return {"Content-Type": "application/json", **internal_headers()}


def _group_headers(group: dict) -> dict:
    """Headers for a call made for a scaling group: the worker states the group's identity, a member of the group's project."""
    project_id = group.get("project_id")
    if not isinstance(project_id, str) or not project_id:
        raise ValueError(f"scaling group {group.get('id')} has no project")
    identity = {
        "sub": f"autoscale:{group['id']}",
        "username": "autoscale",
        "role": "member",
        "roles": ["member"],
        "project_id": project_id,
        "scope_type": "project",
    }
    return {"Content-Type": "application/json", **on_behalf_headers(identity)}


def _peer(service: str) -> str:
    return catalog.url(service).rstrip("/")


def _scaling_peers(group: dict) -> list[str]:
    return ["compute", "orchestration", *(["load-balancer"] if group.get("load_balancer_pool_id") else [])]


def _peers_resolvable(services: list[str]) -> bool:
    """True when every peer resolves; checked before a scaling action so it does not stop half-way."""
    try:
        for service in services:
            _peer(service)
    except catalog.CatalogError as e:
        log.error("Skipping scaling action: %s", e)
        return False
    return True


# ── API Helpers ───────────────────────────────────────────────────────────────

def _get_scaling_groups() -> list[dict]:
    """Get all active scaling groups."""
    try:
        r = requests.get(
            f"{_peer('orchestration')}/scaling-groups?active_only=true",
            headers=_api_headers(),
            timeout=10,
        )
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        log.error("Failed to get scaling groups: %s", e)
    return []


def _get_group_instances(group_id: str) -> list[dict] | None:
    """Get instances in a scaling group; None when they are not known now."""
    try:
        r = requests.get(
            f"{_peer('orchestration')}/scaling-groups/{group_id}/instances",
            headers=_api_headers(),
            timeout=10,
        )
        if r.status_code == 200:
            return r.json()
    except Exception as e:
        log.error("Failed to get group instances: %s", e)
    return None


def _get_server(server_id: str) -> dict | None:
    """Get server details from compute-api."""
    try:
        r = requests.get(
            f"{_peer('compute')}/servers/{server_id}",
            headers=_api_headers(),
            timeout=10,
        )
        if r.status_code == 200:
            return r.json().get("server", r.json())
    except Exception as e:
        log.error("Failed to get server %s: %s", server_id, e)
    return None


def _get_instance_avg_cpu(server_ids: list[str]) -> float | None:
    """Get average CPU across instances from telemetry-api."""
    if not server_ids:
        return None
    
    total_cpu = 0.0
    count = 0
    from_time = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    
    try:
        telemetry = _peer("telemetry")
    except catalog.CatalogError as e:
        log.error("Failed to get CPU for %s: %s", server_ids, e)
        return None

    for server_id in server_ids:
        try:
            r = requests.get(
                f"{telemetry}/telemetry/metrics?instance_id={server_id}&metric_type=cpu_percent&from_time={from_time}&limit=10",
                headers=_api_headers(),
                timeout=10,
            )
            if r.status_code == 200:
                metrics = r.json()
                if metrics:
                    # Take the latest metric
                    total_cpu += metrics[0]["value"]
                    count += 1
        except Exception as e:
            log.debug("Failed to get CPU for %s: %s", server_id, e)
    
    if count == 0:
        return None
    return total_cpu / count


def _spawn_server(group: dict, name: str) -> dict | None:
    """Spawn a new server via compute-api."""
    payload = {
        "name": name,
        "flavor": group["flavor_id"],
        "image": group["image_id"],
        "network": group["network_id"],
    }
    
    try:
        headers = _group_headers(group)
        r = requests.post(
            f"{_peer('compute')}/servers",
            headers=headers,
            json=payload,
            timeout=30,
        )
        if r.status_code in (200, 201, 202):
            return r.json()
        else:
            log.error("Failed to spawn server: %s %s", r.status_code, r.text)
    except Exception as e:
        log.error("Error spawning server: %s", e)
    return None


def _terminate_server(server_id: str, group: dict) -> bool:
    """Terminate a server via compute-api, as a member of the group's project.

    True when nothing is left to terminate: deleted, or not found in the group's project (404, so the group has nothing
    to remove). False when compute refused or failed, so the caller keeps the instance and tries again.
    """
    try:
        headers = _group_headers(group)
        r = requests.delete(
            f"{_peer('compute')}/servers/{server_id}",
            headers=headers,
            timeout=30,
        )
        if r.status_code == 404:
            log.warning("Group %s: server %s not found in project %s, nothing to terminate",
                        group.get("id"), server_id, group.get("project_id"))
            return True
        if r.status_code not in (200, 202, 204):
            log.warning("Group %s: compute refused to terminate server %s: %s %s",
                        group.get("id"), server_id, r.status_code, r.text[:200])
        return r.status_code in (200, 202, 204)
    except Exception as e:
        log.error("Error terminating server %s: %s", server_id, e)
    return False


def _add_member_to_pool(pool_id: str, server: dict, group: dict) -> bool:
    """Add server to load balancer pool, as a member of the group's project."""
    if not pool_id:
        return True
    
    ip_address = server.get("ip_address")
    if not ip_address:
        log.warning("No IP address found for server %s", server.get("id"))
        return False
    
    try:
        headers = _group_headers(group)
        r = requests.post(
            f"{_peer('load-balancer')}/pools/{pool_id}/members",
            headers=headers,
            json={
                "address": ip_address,
                "protocol_port": 80,
                "weight": 1,
                "instance_id": server.get("id"),
            },
            timeout=30,
        )
        if r.status_code not in (200, 201, 202):
            log.warning("Group %s: load balancer refused to add server %s to pool %s: %s %s",
                        group.get("id"), server.get("id"), pool_id, r.status_code, r.text[:200])
        return r.status_code in (200, 201, 202)
    except Exception as e:
        log.error("Error adding member to pool: %s", e)
    return False


def _remove_member_from_pool(pool_id: str, server_id: str, group: dict) -> bool:
    """Remove server from load balancer pool, as a member of the group's project."""
    if not pool_id:
        return True
    
    try:
        headers = _group_headers(group)
        r = requests.delete(
            f"{_peer('load-balancer')}/pools/{pool_id}/members/{server_id}",
            headers=headers,
            timeout=30,
        )
        if r.status_code not in (200, 202, 204):
            log.warning("Group %s: load balancer refused to remove server %s from pool %s: %s %s",
                        group.get("id"), server_id, pool_id, r.status_code, r.text[:200])
        return r.status_code in (200, 202, 204)
    except Exception as e:
        log.error("Error removing member from pool: %s", e)
    return False


# ── Scaling Logic ─────────────────────────────────────────────────────────────

def _record_history(
    group_id: str,
    action: str,
    reason: str,
    server_id: str | None,
    avg_cpu_before: float | None,
    instance_count_before: int,
    instance_count_after: int,
    server_name: str | None = None,
) -> bool:
    """Record scaling history via orchestration-api, which also makes the server one of the group and starts the cooldown."""
    for wait in (2, 5, 0):
        if _post_history(group_id, action, reason, server_id, avg_cpu_before, instance_count_before, instance_count_after, server_name):
            return True
        time.sleep(wait)
    return False


def _post_history(group_id, action, reason, server_id, avg_cpu_before, instance_count_before, instance_count_after, server_name) -> bool:
    try:
        r = requests.post(
            f"{_peer('orchestration')}/scaling-groups/{group_id}/history",
            headers=_api_headers(),
            json={
                "action": action,
                "reason": reason,
                "server_id": server_id,
                "server_name": server_name,
                "avg_cpu_before": avg_cpu_before,
                "instance_count_before": instance_count_before,
                "instance_count_after": instance_count_after,
            },
            timeout=10,
        )
        if r.status_code in (200, 201):
            return True
        log.error("Group %s: the %s was not recorded: %s %s", group_id, action, r.status_code, r.text[:200])
    except Exception as e:
        log.error("Group %s: the %s was not recorded: %s", group_id, action, e)
    return False


def _seconds_since(t: str | None, now: datetime) -> float:
    """Since a time of orchestration-api, which is UTC when it names no zone; for ever when there is none."""
    if not t:
        return float("inf")
    last = datetime.fromisoformat(t.replace("Z", "+00:00"))
    return (now - (last if last.tzinfo else last.replace(tzinfo=timezone.utc))).total_seconds()


def _check_group(group: dict):
    """Evaluate and execute scaling for a single group."""
    group_id = group["id"]
    instances = _get_group_instances(group_id)
    if instances is None:
        return
    active_instances = [i for i in instances if i.get("status") == "active"]
    instance_count = len(active_instances)
    
    now = datetime.now(timezone.utc)
    
    # Check cooldowns
    last_scale_out = group.get("last_scale_out_at")
    last_scale_in = group.get("last_scale_in_at")
    
    # Get average CPU
    server_ids = [i["server_id"] for i in active_instances]
    avg_cpu = _get_instance_avg_cpu(server_ids)
    
    log.debug("Group %s: %d instances, avg CPU %s", group_id, instance_count, avg_cpu)
    
    if avg_cpu is None:
        return
    
    # Scale-out check
    if avg_cpu > group["target_cpu_percent"]:
        if _seconds_since(last_scale_out, now) < group["cooldown_seconds"]:
            log.debug("Scale-out cooldown active for group %s", group_id)
            return
        
        if instance_count >= group["max_instances"]:
            log.info("Group %s already at max instances (%d)", group_id, group["max_instances"])
            return
        
        # Scale out by 1 (or more if needed)
        new_count = min(instance_count + 1, group["max_instances"])
        to_add = new_count - instance_count
        
        if not _peers_resolvable(_scaling_peers(group)):
            return

        log.info("Scaling out group %s: %d -> %d (avg CPU %.1f%%)",
                 group_id, instance_count, new_count, avg_cpu)
        
        for i in range(to_add):
            server_name = f"{group['name']}-asg-{int(time.time())}-{i}"
            server = _spawn_server(group, server_name)
            if server:
                server_id = server.get("id") or server.get("uuid") or server.get("server", {}).get("id")
                if server_id and group.get("load_balancer_pool_id"):
                    server_detail = _get_server(server_id)
                    if server_detail:
                        _add_member_to_pool(group["load_balancer_pool_id"], server_detail, group)
                
                if not _record_history(
                    group_id, "scale_out",
                    f"High CPU usage: {avg_cpu:.1f}%",
                    server_id, avg_cpu,
                    instance_count + i, instance_count + i + 1,
                    server_name,
                ) and server_id:
                    # nobody would know that it belongs to the group, and the next cycle would start another one
                    if group.get("load_balancer_pool_id"):
                        _remove_member_from_pool(group["load_balancer_pool_id"], server_id, group)
                    _terminate_server(server_id, group)
        
        return
    
    # Scale-in check (CPU below 50% of target)
    scale_in_threshold = group["target_cpu_percent"] * 0.5
    if avg_cpu < scale_in_threshold and instance_count > group["min_instances"]:
        if _seconds_since(last_scale_in, now) < group["scale_in_cooldown_seconds"]:
            log.debug("Scale-in cooldown active for group %s", group_id)
            return
        
        # Scale in by 1, remove newest instance
        new_count = max(instance_count - 1, group["min_instances"])
        to_remove = instance_count - new_count
        
        # Sort by created_at descending
        sorted_instances = sorted(
            active_instances,
            key=lambda x: x.get("created_at", ""),
            reverse=True,
        )
        
        if not _peers_resolvable(_scaling_peers(group)):
            return

        log.info("Scaling in group %s: %d -> %d (avg CPU %.1f%%)",
                 group_id, instance_count, new_count, avg_cpu)
        
        for i in range(to_remove):
            if i >= len(sorted_instances):
                break
            inst = sorted_instances[i]
            server_id = inst["server_id"]
            
            # Remove from LB pool first (drain)
            if group.get("load_balancer_pool_id"):
                _remove_member_from_pool(group["load_balancer_pool_id"], server_id, group)
            
            # Terminate server; when compute refused or failed the instance stays and the next cycle tries again
            if not _terminate_server(server_id, group):
                continue
            
            _record_history(
                group_id, "scale_in",
                f"Low CPU usage: {avg_cpu:.1f}%",
                server_id, avg_cpu,
                instance_count - i, instance_count - i - 1,
            )


def main_loop():
    """Main monitoring loop."""
    log.info("Orchestration Worker started (monitor_interval=%ds)", MONITOR_INTERVAL)
    
    while True:
        try:
            groups = _get_scaling_groups()
            for group in groups:
                try:
                    _check_group(group)
                except Exception as e:
                    log.exception("Error checking group %s: %s", group.get("id"), e)
        except Exception as e:
            log.exception("Error in monitoring loop: %s", e)
        
        time.sleep(MONITOR_INTERVAL)


if __name__ == "__main__":
    main_loop()
