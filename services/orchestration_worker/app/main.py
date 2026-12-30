from __future__ import annotations
from shared.config import load_service_config
load_service_config("orchestration-worker")
"""
cloudx Orchestration Worker — Auto-Scaling Group Monitor
=========================================================

Background worker service (Phase 6.2) that:
  • Monitors the average CPU of instances in a scaling group
  • Decides how many servers that load needs; orchestration-api makes them (app/scaling.py)
  • Asks orchestration-api for the upkeep of every group

Database: cloudx_orchestration
"""


import logging
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests
from shared import catalog
from shared.internal import internal_headers


log = logging.getLogger("orchestration-worker")

# ── Config ────────────────────────────────────────────────────────────────────
AUTH_API_URL = os.getenv("AUTH_API_URL", "http://auth-api:8000").rstrip("/")

MONITOR_INTERVAL = int(os.getenv("MONITOR_INTERVAL", "30"))  # seconds
WINDOW = 300   # seconds whose average is the CPU of a server; samples come every 30 seconds
SPARE = 0.9    # a group gets smaller when the others stay below this part of the target
AT_ONCE = 8   # groups; one with a slow upkeep does not keep the others waiting

logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s [%(name)s] %(levelname)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

def _api_headers() -> dict:
    return {"Content-Type": "application/json", **internal_headers()}


def _peer(service: str) -> str:
    return catalog.url(service).rstrip("/")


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


def _tend(group_id: str) -> dict | None:
    """The upkeep of a group, which orchestration-api does: how the group is afterwards, None when that is not known."""
    r = requests.post(f"{_peer('orchestration')}/internal/scaling-groups/{group_id}/tend", headers=_api_headers(), json={}, timeout=300)
    if r.status_code == 200:
        return r.json()
    log.error("Group %s: no upkeep: %s %s", group_id, r.status_code, r.text[:200])
    return None


def _get_instance_cpu(servers: list[dict]) -> list[float]:
    """The average CPU of the last five minutes of each server that telemetry-api knows it of. What was before a server was ready is its start, not its load."""
    known, now = [], datetime.now(timezone.utc)

    try:
        telemetry = _peer("telemetry")
    except catalog.CatalogError as e:
        log.error("Failed to get CPU for %s: %s", [s["server_id"] for s in servers], e)
        return []

    for server in servers:
        server_id, from_time = server["server_id"], (now - timedelta(seconds=min(WINDOW, _seconds_since(server.get("ready_at"), now)))).isoformat()
        try:
            r = requests.get(
                f"{telemetry}/telemetry/metrics?instance_id={server_id}&metric_type=cpu_percent&since={quote(from_time)}&limit=100",
                headers=_api_headers(),
                timeout=10,
            )
            if r.status_code == 200:
                metrics = r.json()
                if metrics:
                    known.append(sum(m["value"] for m in metrics) / len(metrics))
        except Exception as e:
            log.debug("Failed to get CPU for %s: %s", server_id, e)
    return known


# ── Scaling Logic ─────────────────────────────────────────────────────────────

def _change(group: dict, action: str, reason: str, count: int, avg_cpu: float, amount: int = 1) -> None:
    """orchestration-api does it, once, however many workers ask."""
    log.info("Group %s: %s by %d with %d servers (%s)", group["id"], action, amount, count, reason)
    r = requests.post(f"{_peer('orchestration')}/internal/scaling-groups/{group['id']}/change", headers=_api_headers(), timeout=120,
                      json={"action": action, "reason": reason, "count": count, "avg_cpu": avg_cpu, "amount": amount})
    if r.status_code in (400, 409):
        log.info("Group %s: no %s: %s", group["id"], action, r.text[:200])
    elif r.status_code != 200:
        log.error("Group %s: the %s failed: %s %s", group["id"], action, r.status_code, r.text[:200])


def _seconds_since(t: str | None, now: datetime) -> float:
    """Since a time of orchestration-api, which is UTC when it names no zone; for ever when there is none."""
    if not t:
        return float("inf")
    last = datetime.fromisoformat(t.replace("Z", "+00:00"))
    return (now - (last if last.tzinfo else last.replace(tzinfo=timezone.utc))).total_seconds()


def _check_group(group: dict, instances: list[dict]) -> None:
    """As many servers as the load needs for the CPU target: several more at once, but only one less at a time."""
    group_id, now, count, target = group["id"], datetime.now(timezone.utc), len(instances), group.get("target_cpu_percent")
    here = group["server_count"]
    active = [i for i in instances if i.get("status") == "active"]
    if target is None or not active:
        return
    known = _get_instance_cpu([i for i in active if i.get("ready", True)])
    if not known:
        return
    load = sum(known)
    avg_cpu = load / len(known)
    log.debug("Group %s: %d instances, avg CPU %s of %d", group_id, count, avg_cpu, len(known))
    needed = math.ceil(load / target - 1e-9) + here - len(known)   # the others are taken to be right as they are
    if needed > here:
        if here < group["desired_instances"] or here >= group["max_instances"] or _seconds_since(group.get("last_scale_out_at"), now) < group["cooldown_seconds"]:
            return
        _change(group, "scale_out", f"High CPU usage: {avg_cpu:.1f}%", count, avg_cpu, min(needed, group["max_instances"]) - here)
    elif load <= (len(known) - 1) * target * SPARE or load == 0:
        if len(known) < len(active):   # the others may be busy
            log.info("Group %s: the CPU of %d of %d servers is not known, none is removed", group_id, len(active) - len(known), len(active))
            return
        if here > group["desired_instances"] or here <= group["min_instances"] or _seconds_since(group.get("last_scale_in_at"), now) < group["scale_in_cooldown_seconds"]:
            return
        _change(group, "scale_in", f"Low CPU usage: {avg_cpu:.1f}%", count, avg_cpu)


def _look_after(group: dict) -> None:
    try:
        now = _tend(group["id"])
        if now and now["group"]:
            _check_group(now["group"], now["instances"])
    except Exception as e:
        log.exception("Error checking group %s: %s", group.get("id"), e)


def one_round() -> None:
    groups = _get_scaling_groups()
    with ThreadPoolExecutor(AT_ONCE) as pool:
        list(pool.map(_look_after, groups))


def main_loop():
    """Main monitoring loop."""
    log.info("Orchestration Worker started (monitor_interval=%ds)", MONITOR_INTERVAL)
    
    while True:
        try:
            one_round()
        except Exception as e:
            log.exception("Error in monitoring loop: %s", e)
        
        time.sleep(MONITOR_INTERVAL)


if __name__ == "__main__":
    main_loop()
