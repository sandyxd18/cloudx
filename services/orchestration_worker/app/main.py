from __future__ import annotations
from shared.config import load_service_config
load_service_config("orchestration-worker")
"""
cloudx Orchestration Worker — Auto-Scaling Group Monitor
=========================================================

Background worker service (Phase 6.2) that:
  • Monitors the average CPU of instances in a scaling group
  • Decides on a scale-out or a scale-in; orchestration-api does it (app/scaling.py)
  • Passes on what alarms ask for (a scaling request in orchestration-api)
  • Asks orchestration-api for the upkeep of every group

Database: cloudx_orchestration
"""


import logging
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests
from shared import catalog
from shared.internal import internal_headers


log = logging.getLogger("orchestration-worker")

# ── Config ────────────────────────────────────────────────────────────────────
AUTH_API_URL = os.getenv("AUTH_API_URL", "http://auth-api:8000").rstrip("/")

MONITOR_INTERVAL = int(os.getenv("MONITOR_INTERVAL", "30"))  # seconds
REQUEST_LIVES = 180   # seconds that a request of an alarm is worth, see orchestration-api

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


def _get_instance_cpu(server_ids: list[str]) -> list[float]:
    """The latest CPU of each server that telemetry-api knows it of."""
    known = []
    from_time = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    
    try:
        telemetry = _peer("telemetry")
    except catalog.CatalogError as e:
        log.error("Failed to get CPU for %s: %s", server_ids, e)
        return []

    for server_id in server_ids:
        try:
            r = requests.get(
                f"{telemetry}/telemetry/metrics?instance_id={server_id}&metric_type=cpu_percent&since={quote(from_time)}&limit=1",
                headers=_api_headers(),
                timeout=10,
            )
            if r.status_code == 200:
                metrics = r.json()
                if metrics:
                    known.append(metrics[0]["value"])
        except Exception as e:
            log.debug("Failed to get CPU for %s: %s", server_id, e)
    return known


# ── Scaling Logic ─────────────────────────────────────────────────────────────

def _change(group: dict, action: str, reason: str, count: int, avg_cpu: float | None = None, asked: bool = False) -> None:
    """orchestration-api does it, once, however many workers ask."""
    log.info("Group %s: %s with %d servers (%s)", group["id"], action, count, reason)
    r = requests.post(f"{_peer('orchestration')}/internal/scaling-groups/{group['id']}/change", headers=_api_headers(), timeout=120,
                      json={"action": action, "reason": reason, "count": count, "avg_cpu": avg_cpu, "asked": asked})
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
    """Evaluate and execute scaling for a single group: what an alarm asked for, else what the CPU target needs."""
    group_id, now, count = group["id"], datetime.now(timezone.utc), len(instances)
    asked, target = group.get("requested_action"), group.get("target_cpu_percent")
    if asked and _seconds_since(group.get("requested_at"), now) < REQUEST_LIVES:   # orchestration-api checked the cooldown when it took the request
        _change(group, asked, group.get("requested_reason") or "An alarm asked for it", count, asked=True)
        return
    active = [i["server_id"] for i in instances if i.get("status") == "active"]
    if target is None or not active:
        return
    known = _get_instance_cpu(active)
    if not known:
        return
    avg_cpu = sum(known) / len(known)
    log.debug("Group %s: %d instances, avg CPU %s of %d", group_id, count, avg_cpu, len(known))
    if avg_cpu > target:
        if count >= group["max_instances"] or _seconds_since(group.get("last_scale_out_at"), now) < group["cooldown_seconds"]:
            return
        _change(group, "scale_out", f"High CPU usage: {avg_cpu:.1f}%", count, avg_cpu)
    elif avg_cpu < target * 0.5:   # below half of the target
        if len(known) < len(active):   # the others may be busy
            log.info("Group %s: the CPU of %d of %d servers is not known, none is removed", group_id, len(active) - len(known), len(active))
            return
        if count <= group["min_instances"] or _seconds_since(group.get("last_scale_in_at"), now) < group["scale_in_cooldown_seconds"]:
            return
        _change(group, "scale_in", f"Low CPU usage: {avg_cpu:.1f}%", count, avg_cpu)


def one_round() -> None:
    for group in _get_scaling_groups():
        try:
            now = _tend(group["id"])
            if now and now["group"]:
                _check_group(now["group"], now["instances"])
        except Exception as e:
            log.exception("Error checking group %s: %s", group.get("id"), e)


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
