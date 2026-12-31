from __future__ import annotations
from shared.config import load_service_config
load_service_config("compute-worker")

"""
cloudx Compute Worker — AMQP Consumer (Compute Hypervisor Worker)
================================================================

Consumes messages from RabbitMQ queue ``compute``.
Uses existing libvirt/worker modules for hypervisor operations.
DB updates go through the Conductor service via RPC.

All lifecycle operations (spawn, delete, start, stop, etc.) are async
RPC Cast handlers. Console log and VNC info are RPC Call handlers
(they return a reply to the caller).

A background thread (``sync_power_states_loop``) also runs alongside the AMQP
consumer, polling libvirt every ``SYNC_POWER_STATE_INTERVAL`` seconds (default
30s) to correct DB drift when a domain stops/disappears outside of our own
RPC handlers (crash, OOM, host reboot, `virsh destroy`, ...). See
``sync_power_states`` for the reconciliation rules.
"""


import logging
import os
import socket
import sys
import threading
import time
from collections import deque
from pathlib import Path

import psutil
import requests

# Append parent so shared/ is importable
from shared import catalog  # noqa: E402
from shared.internal import internal_headers  # noqa: E402
from shared.rpc import RPCClient, RPCConsumer, host_queue  # noqa: E402

from . import console_proxy, disk_backup, guest_freeze, iscsi, libvirt_driver, live_migration, network_manager, port_chassis, volume_manager, worker  # noqa: E402
from .config import COMPUTE_HOST, CONSOLE_PROXY_HOST, LIBVIRT_URI, OVS_BRIDGE, ROOT_VOLUME_WAIT_TIMEOUT, endpoint  # noqa: E402
FENCED_FLAG = Path("/var/lib/cloudx/ha-watchdog/fenced")  # written by cloudx-ha-watchdog after it destroyed VMs
from shared.proc import CommandError, run, succeeds
from .utils import tool_available  # noqa: E402
from pathlib import Path  # noqa: E402

# ── Config ────────────────────────────────────────────────────────────────────

RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://cloudx:cloudx@127.0.0.1:5672/")
LOG_LEVEL    = os.getenv("LOG_LEVEL", "INFO")

def _meminfo_mb() -> int:
    with open("/proc/meminfo") as f:
        return int(f.readline().split()[1]) // 1024  # MemTotal is the first line, in kB


def placement_registration_loop() -> None:
    """Background daemon loop — registers compute node in Placement API."""
    log.info("[placement] node registration loop started (host=%s)", COMPUTE_HOST)
    while True:
        try:
            base = f"{catalog.url('placement').rstrip('/')}/internal/resource_providers"
            r = requests.post(base, json={"name": COMPUTE_HOST}, headers=internal_headers(), timeout=5)
            if r.status_code in (200, 201, 409):
                # Inventory is refreshed on every start; allocation ratios follow the OpenStack defaults.
                ram_mb = int(os.getenv("PLACEMENT_TOTAL_RAM_MB") or _meminfo_mb())
                vcpu = int(os.getenv("PLACEMENT_TOTAL_VCPU") or os.cpu_count() or 1)
                inv = {
                    "VCPU": {"total": vcpu, "max_unit": vcpu, "allocation_ratio": float(os.getenv("CPU_ALLOCATION_RATIO", "16"))},
                    "MEMORY_MB": {"total": ram_mb, "reserved": int(os.getenv("RESERVED_HOST_MEMORY_MB", "512")),
                                  "max_unit": ram_mb, "allocation_ratio": float(os.getenv("RAM_ALLOCATION_RATIO", "1.5"))},
                }
                requests.put(f"{base}/{COMPUTE_HOST}/inventories", json={"inventories": inv}, headers=internal_headers(), timeout=5).raise_for_status()
                log.info("[placement] node '%s' registered in Placement API (%s)", COMPUTE_HOST, inv)
                break
        except Exception as exc:
            log.debug("[placement] registration retry for '%s': %s", COMPUTE_HOST, exc)
        time.sleep(10)
SYNC_POWER_STATE_INTERVAL = int(os.getenv("SYNC_POWER_STATE_INTERVAL", "30"))

# Instance monitoring (EC2-style "Monitoring" tab): sample every 10s, keep 24h.
# ponytail: in-memory ring buffer, lost on worker restart. Upgrade path is a
# dedicated monitoring service/timeseries DB — planned separately by the user.
METRICS_SAMPLE_INTERVAL = int(os.getenv("METRICS_SAMPLE_INTERVAL", "10"))
METRICS_RETENTION_HOURS = int(os.getenv("METRICS_RETENTION_HOURS", "24"))
METRICS_BUFFER_SIZE = max(1, (METRICS_RETENTION_HOURS * 3600) // METRICS_SAMPLE_INTERVAL)

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(name)s] %(levelname)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("compute-worker")

# Cached resolved URL for block-store-api (probed at first use)
_resolved_block_store_url: str = ""

# RPC client for calling conductor
_rpc = RPCClient(RABBITMQ_URL)


# ═══════════════════════════════════════════════════════════════════════════════
# Conductor helpers
# ═══════════════════════════════════════════════════════════════════════════════

def conductor_update_server(server_id: str, fields: dict) -> None:
    """Call conductor to update server fields (status, host, mac, etc.)."""
    _rpc.cast("conductor", "update_server", {
        "server_id": server_id,
        "fields": fields,
    })


def conductor_mark_error(server_id: str, error_message: str) -> None:
    """Call conductor to mark server as ERROR."""
    _rpc.cast("conductor", "mark_server_error", {
        "server_id": server_id,
        "error_message": error_message,
    })


def conductor_delete_record(server_id: str) -> None:
    """Call conductor to hard-delete server record."""
    _rpc.cast("conductor", "delete_server_record", {
        "server_id": server_id,
    })


def _notify_action_finish(server_id: str | None, result: str = "success", message: str | None = None, action: str | None = None,
                          target_host: str | None = None, action_id: str | None = None) -> None:
    """Close the server's open action in compute-api. A finished live migration also names its target host, so
    compute-api can set host and status itself when the conductor cast was lost, and the id of its action row, so a
    late report of an older migration does not settle a newer one."""
    if not server_id:
        return
    body = {"result": result, "message": message, "action": action}
    if target_host:
        body["target_host"] = target_host
    if action_id:
        body["action_id"] = action_id
    try:
        api_url = catalog.url("compute").rstrip("/")
        requests.post(
            f"{api_url}/internal/servers/{server_id}/actions/finish",
            json=body,
            headers=internal_headers(),
            timeout=5,
        )
    except Exception as exc:
        log.warning("could not notify compute-api of action finish for %s: %s", server_id, exc)


def reconcile_stale_domains() -> None:
    """Destroy/undefine local domains that the API says now live on another host (evacuate cleanup)."""
    try:
        domain_states = libvirt_driver.get_all_domain_states()
    except Exception as exc:
        log.warning("[reconcile] could not read libvirt domain states: %s", exc)
        return
    if not domain_states:
        return
    try:
        api_url = catalog.url("compute").rstrip("/")
        resp = requests.get(f"{api_url}/internal/servers", headers=internal_headers(), timeout=5)
        if resp.status_code != 200:
            return
        all_servers = resp.json().get("servers", [])
    except Exception as exc:
        log.warning("[reconcile] could not fetch servers from API: %s", exc)
        return

    domain_to_host = {s["libvirt_domain_name"]: s["host"] for s in all_servers if s.get("libvirt_domain_name")}
    # A migrating server has its domain on both hosts and the API host is not settled yet: leave both copies alone.
    migrating = {s["libvirt_domain_name"] for s in all_servers if s.get("libvirt_domain_name") and s.get("status") == "MIGRATING"}
    for domain_name in domain_states:
        if domain_name in migrating:
            continue
        api_host = domain_to_host.get(domain_name)
        if api_host and api_host != COMPUTE_HOST:
            log.warning("[reconcile] domain %s host in API is %s (this node=%s) — destroying stale domain", domain_name, api_host, COMPUTE_HOST)
            try:
                taps = libvirt_driver.interface_taps(domain_name)  # read before the domain is undefined
            except Exception as exc:  # best-effort: the domain must still go, a missed tap is only logged
                log.warning("[reconcile] could not read the taps of %s: %s", domain_name, exc)
                taps = []
            try:
                sessions = libvirt_driver.iscsi_sessions(domain_name)  # read before the domain is undefined
                libvirt_driver.delete(domain_name)
            except Exception as exc:
                log.error("[reconcile] failed to destroy stale domain %s: %s", domain_name, exc)
                continue
            for tap in taps:  # a tap left in OVS keeps its iface-id: ovn-controller here and on the new host then fight for the port
                try:
                    network_manager.delete_tap(tap)
                except Exception as exc:
                    log.warning("[reconcile] could not delete tap %s of %s: %s", tap, domain_name, exc)
            for portal, target in sessions:  # the evacuated VM lives elsewhere; drop its leftover session here
                try:
                    iscsi.logout(portal, target)
                except Exception as exc:  # best-effort: the domain is already gone; a stale session only wastes a login
                    log.warning("[reconcile] could not log out %s: %s", target, exc)


# How long worker-start recovery waits for an aborted migration job to end, and how often it looks.
RECOVER_ABORT_WAIT_SECONDS = 30
_RECOVER_POLL_SECONDS = 1.0
RECOVERED_MESSAGE = "the compute worker restarted during the live migration; the migration was aborted"


def _stop_migration_job(domain: str) -> bool:
    """True when the domain has no libvirt job (any more): abort a running one and wait for it to end."""
    if not libvirt_driver.active_job(domain):
        return True
    log.warning("[recover] %s still has a libvirt job (the migration libvirtd kept running); aborting it", domain)
    try:
        libvirt_driver.abort_job(domain)
    except Exception as exc:  # the job may have ended on its own meanwhile; the loop below tells
        log.warning("[recover] abortJob on %s failed: %s", domain, exc)
    deadline = time.monotonic() + RECOVER_ABORT_WAIT_SECONDS
    while libvirt_driver.active_job(domain):
        if time.monotonic() >= deadline:
            return False
        time.sleep(_RECOVER_POLL_SECONDS)
    return True


def _recover_migrating_server(server: dict, domain_states: dict) -> None:
    if "live_migrate_action_id" in server and not server["live_migrate_action_id"]:
        # no open live_migrate action: a cold migrate (MIGRATING with host = its target, the build's domain running
        # here). Its own build path settles it; an "error" live_migrate finish would close a stale row and re-claim.
        # (A compute-api that does not send the field gets the old behaviour.)
        return
    domain = server.get("libvirt_domain_name")
    if domain_states.get(domain) != "RUNNING":
        return  # not here (evacuate, or the guest moved): nothing to decide on this node
    if not _stop_migration_job(domain):
        log.warning("[recover] server %s stays MIGRATING: the migration job of %s did not stop within %s s; check "
                    "`virsh domjobinfo %s` and docs/live-migration.md", server["id"], domain, RECOVER_ABORT_WAIT_SECONDS, domain)
        return
    if libvirt_driver.domain_state(domain) != "RUNNING":
        # the move completed as the job was aborted: ACTIVE with this host would let the target's reconciler destroy it
        log.warning("[recover] server %s stays MIGRATING: %s is no longer running here after its job ended",
                    server["id"], domain)
        return
    log.warning("[recover] server %s is MIGRATING but its domain runs here with no job — back to ACTIVE", server["id"])
    conductor_update_server(server["id"], {"status": "ACTIVE", "error_message": None})
    if server.get("port_ids"):  # the guest stays here: no multi-chassis binding to the target may be left on its ports
        port_chassis.end(endpoint({}, "_networking_url", "NETWORKING_API_URL"), server["port_ids"])
    # "error" makes compute-api move the placement claim back here (it went to the target when the migration began)
    action_id = server.get("live_migrate_action_id")
    _notify_action_finish(server["id"], "error", RECOVERED_MESSAGE, "live_migrate",
                          **({"action_id": action_id} if action_id else {}))


def recover_migrating_servers() -> None:
    """At worker start: free a server that is still MIGRATING but whose domain runs here.

    A migration is driven by one handler; if the worker restarted while it ran, nothing is left to finish it and the
    server would stay MIGRATING for good. libvirtd may still be running the peer-to-peer job, which could complete
    the move later; so a job still running is aborted first. Only when the domain then runs here with no job does
    the server go back to ACTIVE, with an "error" finish so the claim returns. Never raises.
    """
    try:
        domain_states = libvirt_driver.get_all_domain_states()
        api_url = catalog.url("compute").rstrip("/")
        resp = requests.get(f"{api_url}/internal/servers", headers=internal_headers(), timeout=5)
        if resp.status_code != 200:
            log.warning("[recover] compute-api answered %s; migrating servers are not recovered", resp.status_code)
            return
        all_servers = resp.json().get("servers", [])
    except Exception as exc:
        log.warning("[recover] could not recover migrating servers: %s", exc)
        return
    for server in all_servers:
        if server.get("status") != "MIGRATING" or server.get("host") != COMPUTE_HOST:
            continue
        try:
            _recover_migrating_server(server, domain_states)
        except Exception as exc:
            log.warning("[recover] could not recover migrating server %s: %s", server.get("id"), exc)


# ═══════════════════════════════════════════════════════════════════════════════
# Power-state reconciliation (_sync_power_states reconciliation)
# ═══════════════════════════════════════════════════════════════════════════════
#
# Anything that stops a domain outside our own RPC handlers — `virsh destroy`,
# a libvirtd restart, an OOM kill, a host kernel/package upgrade tearing down
# qemu processes — leaves compute_servers.status stuck at whatever it was
# before (usually ACTIVE), because nothing tells the database. This loop is
# the fix: periodically diff what libvirt actually has against what the DB
# thinks, and correct the DB.
#
# Statuses mid-transition (BUILD, DELETING, REBOOT, REBUILD, RESIZE,
# VERIFY_RESIZE, RESCUE, PAUSING, SHELVED_OFFLOADED, UNSHELVING, ...) are left
# alone — an RPC handler already owns that server and will set its own
# terminal status. We only correct the steady states: ACTIVE, SHUTOFF, PAUSED,
# SUSPENDED.

# Steady-state statuses this loop is allowed to correct. Any other status
# means a handler is actively mid-flight — do not touch it.
_SYNC_MANAGED_STATUSES = {"ACTIVE", "SHUTOFF", "PAUSED", "SUSPENDED"}

# Expected DB status for each hypervisor-reported power state.
_EXPECTED_STATUS_FOR_POWER_STATE = {
    "RUNNING": "ACTIVE",
    "PAUSED": "PAUSED",
    # Suspended to disk: libvirt calls it shut off, get_all_domain_states tells it apart by the managed save.
    "SUSPENDED": "SUSPENDED",
    # A domain that libvirt reports as SHUTOFF, or one missing entirely
    # (destroyed/undefined outside of our control), both mean: not running.
    "SHUTOFF": "SHUTOFF",
    "MISSING": "SHUTOFF",
}


AUTO_RECOVERY = os.getenv("AUTO_RECOVERY_ENABLED", "true").lower() in ("1", "true", "yes")
RESTARTS, RESTART_WINDOW = 3, 600   # a guest is started again at most this often in so many seconds
_restarts: dict[str, list[float]] = {}   # server id -> when


def _restart(server: dict, domain_name: str) -> bool:
    """Start a guest that stopped although nobody asked. True when its record is settled: it runs again, or it has
    stopped too often and is in ERROR now, where its owner can look at it and start it."""
    server_id, now = server["id"], time.monotonic()
    before = [t for t in _restarts.get(server_id, []) if now - t < RESTART_WINDOW]
    why = libvirt_driver.stop_reason(domain_name)
    if len(before) >= RESTARTS:
        _restarts.pop(server_id, None)
        log.error("[auto-recovery] server %s stopped %d times in %d minutes (%s): not started again", server_id, len(before) + 1, RESTART_WINDOW // 60, why)
        conductor_mark_error(server_id, f"the guest stopped {len(before) + 1} times in {RESTART_WINDOW // 60} minutes (the last time: {why}); it is not started again by itself")
        return True
    log.warning("[auto-recovery] server %s (%s): domain '%s' stopped (%s), starting it", server.get("name"), server_id, domain_name, why)
    try:
        libvirt_driver.start(domain_name)
    except Exception as exc:
        log.error("[auto-recovery] failed to restart server %s: %s", server.get("name"), exc)
        return False
    _restarts[server_id] = [*before, now]
    try:
        _rpc.publish_event("server.auto_restart", {"server_id": server_id, "project_id": server.get("project_id"), "reason": why, "attempt": len(before) + 1})
    except Exception as exc:  # best-effort: the guest runs
        log.warning("event server.auto_restart not sent: %s", exc)
    return True


def _node_goes_down() -> bool:
    """libvirt-guests asks every guest to shut down then, which looks like a guest that did so by itself."""
    return (run(["systemctl", "is-system-running"], check=False).stdout or "").strip() == "stopping"


def _shut_down_inside(server: dict) -> None:
    """Its user turned it off, so it stays off."""
    log.info("[sync] server %s (%s) was shut down from inside", server.get("name"), server["id"])
    conductor_update_server(server["id"], {"status": "SHUTOFF"})
    try:
        _rpc.publish_event("server.guest_shutdown", {"server_id": server["id"], "project_id": server.get("project_id")})
    except Exception as exc:  # best-effort: the status says it too
        log.warning("event server.guest_shutdown not sent: %s", exc)


def sync_power_states() -> None:
    """One reconciliation pass: compare libvirt reality against the DB.

    Never raises — errors are logged and the next scheduled pass will retry.
    """
    reconcile_stale_domains()
    try:
        result = _rpc.call("conductor", "get_host_servers", {"host": COMPUTE_HOST}, timeout=10)
    except Exception as exc:
        log.warning("[sync] could not fetch host servers from conductor: %s", exc)
        return
    servers = result.get("servers", [])
    if not servers:
        return

    try:
        domain_states = libvirt_driver.get_all_domain_states()
    except Exception as exc:
        log.warning("[sync] could not read libvirt domain states, skipping pass: %s", exc)
        return

    frozen = guest_freeze.frozen()
    for server in servers:
        db_status = server.get("status")
        if db_status not in _SYNC_MANAGED_STATUSES:
            continue  # a handler owns this server right now (BUILD, DELETING, ...)

        domain_name = server.get("libvirt_domain_name")
        if not domain_name:
            continue  # not spawned yet / no hypervisor domain to check
        if domain_name in frozen:
            continue  # paused for a moment by a group snapshot: its status does not change

        power_state = domain_states.get(domain_name, "MISSING")
        expected_status = _EXPECTED_STATUS_FOR_POWER_STATE[power_state]

        if expected_status != db_status:
            # ACTIVE in the DB but not running: crashed, powered off outside CloudX, or suspended and then asked to
            # resume (start restores the managed save)
            down = db_status == "ACTIVE" and power_state in ("SHUTOFF", "MISSING", "SUSPENDED")
            if down and FENCED_FLAG.exists():
                continue  # self-fenced by the HA watchdog: leave it for the evacuation, never restart or rewrite it
            if down and power_state == "SHUTOFF" and libvirt_driver.stop_reason(domain_name) == libvirt_driver.INSIDE:
                if not _node_goes_down():
                    _shut_down_inside(server)
                continue
            if AUTO_RECOVERY and down and _restart(server, domain_name):
                continue

            log.warning(
                "[sync] server %s (%s): domain '%s' is %s on hypervisor but DB says %s — correcting to %s",
                server.get("name"), server.get("id"), domain_name, power_state, db_status, expected_status,
            )
            conductor_update_server(server["id"], {"status": expected_status})


def node_address(toward: str = "") -> str | None:
    """This node's address as the NFS server sees it: COMPUTE_NFS_ADDRESS, else the local address of the route to the
    ha-api URL `toward` (a UDP socket is connected, no packet is sent). None when neither is known."""
    configured = os.getenv("COMPUTE_NFS_ADDRESS", "").strip()
    if configured:
        return configured
    try:
        from urllib.parse import urlparse
        target = urlparse(toward)
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect((target.hostname, target.port or 80))
            return probe.getsockname()[0]
        finally:
            probe.close()
    except Exception:  # best-effort: an unresolvable host, no route or an empty URL just means "address unknown"
        return None


def send_heartbeat() -> None:
    """Tell ha-api this node is alive (and which iSCSI initiator and NFS address to fence if it is not). Never raises."""
    try:
        from . import iscsi
        body, last = {"initiator_iqn": iscsi.initiator_iqn()}, None
        for base in (u.strip().rstrip("/") for u in catalog.url("ha").split(",") if u.strip()):  # the override may list several instances
            address = node_address(base)
            if address:
                body["address"] = address
            try:
                requests.post(f"{base}/internal/heartbeat/{COMPUTE_HOST}", json=body, headers=internal_headers(), timeout=5)
                return  # state lives in the shared DB, one instance is enough
            except Exception as exc:  # best-effort: try the next ha-api
                last = exc
        if last:
            raise last
    except Exception as exc:  # best-effort: ha-api down or open-iscsi missing must not hurt the worker
        log.debug("heartbeat failed: %s", exc)


def heartbeat_loop() -> None:
    while True:
        send_heartbeat()
        time.sleep(10)


def report_to_placement() -> None:
    """Tell placement that this node takes servers and how busy it is; it chooses no node that stopped telling. A node whose libvirt
    does not answer says nothing: it could not start a server. Never raises."""
    try:
        running = sum(state == "RUNNING" for state in libvirt_driver.get_all_domain_states().values())
        memory = psutil.virtual_memory()
        requests.post(f"{catalog.url('placement').rstrip('/')}/internal/resource_providers/{COMPUTE_HOST}/heartbeat", headers=internal_headers(), timeout=5, json={
            "host": COMPUTE_HOST, "running_vms": running, "cpu_percent_used": psutil.cpu_percent(),
            "memory_mb_total": memory.total >> 20, "memory_mb_used": (memory.total - memory.available) >> 20})
    except Exception as exc:  # best-effort: tried again in a few seconds
        log.debug("report to placement failed: %s", exc)


def placement_report_loop() -> None:
    """Apart from the heartbeat to ha-api: neither waits for the other."""
    while True:
        report_to_placement()
        time.sleep(10)


def sync_power_states_loop() -> None:
    """Background daemon loop — runs sync_power_states() every SYNC_POWER_STATE_INTERVAL seconds."""
    log.info("[sync] power-state reconciliation loop started (interval=%ds, host=%s)",
              SYNC_POWER_STATE_INTERVAL, COMPUTE_HOST)
    while True:
        time.sleep(SYNC_POWER_STATE_INTERVAL)
        sync_power_states()


# ═══════════════════════════════════════════════════════════════════════════════
# Instance monitoring (EC2-style "Monitoring" tab) — sampling + ring buffer
# ═══════════════════════════════════════════════════════════════════════════════
#
# Every METRICS_SAMPLE_INTERVAL seconds, snapshot raw libvirt counters for every
# RUNNING instance and diff them against the previous sample to derive rates
# (CPU %, bytes/sec, IOPS). Samples are kept in a per-server ring buffer capped
# at METRICS_RETENTION_HOURS (24h @ 10s = 8640 points/server) — this is an
# in-process cache, not durable storage; it resets on worker restart.

# server_id -> deque of {timestamp (epoch seconds), cpu_percent, mem_used_mb,
#                         mem_total_mb, net_rx_bps, net_tx_bps, disk_read_bps,
#                         disk_write_bps, disk_read_iops, disk_write_iops}
_metrics_history: dict[str, deque] = {}
# server_id -> last raw counters, for delta/rate computation between samples.
_metrics_last_raw: dict[str, dict] = {}
_metrics_lock = threading.Lock()


def _compute_rate(current: dict, previous: dict | None) -> dict:
    """Diff two raw counter samples into per-second rates + a CPU percentage."""
    now_wall = time.time()
    mem_total_mb = round((current.get("mem_total_kb") or 0) / 1024, 1)
    mem_used_kb = current.get("mem_used_kb")
    mem_used_mb = round(mem_used_kb / 1024, 1) if mem_used_kb is not None else None

    sample = {
        "timestamp": now_wall,
        "cpu_percent": 0.0,
        "mem_used_mb": mem_used_mb,
        "mem_total_mb": mem_total_mb,
        "mem_percent": round((mem_used_mb / mem_total_mb) * 100, 1) if mem_used_mb and mem_total_mb else None,
        "net_rx_bps": 0.0,
        "net_tx_bps": 0.0,
        "disk_read_bps": 0.0,
        "disk_write_bps": 0.0,
        "disk_read_iops": 0.0,
        "disk_write_iops": 0.0,
    }

    if not previous:
        return sample  # first sample for this server — no delta possible yet

    elapsed = current["timestamp"] - previous["timestamp"]
    if elapsed <= 0:
        return sample

    nr_vcpus = max(1, current.get("nr_vcpus") or 1)
    cpu_delta_ns = current["cpu_time_ns"] - previous["cpu_time_ns"]
    # cpu_time_ns is cumulative ns of CPU consumed across all vCPUs.
    # % = (ns consumed / (elapsed_s * 1e9 * nr_vcpus)) * 100
    cpu_percent = (cpu_delta_ns / (elapsed * 1_000_000_000 * nr_vcpus)) * 100
    sample["cpu_percent"] = round(max(0.0, min(100.0, cpu_percent)), 1)

    def rate(key: str) -> float:
        delta = current.get(key, 0) - previous.get(key, 0)
        return round(max(0.0, delta) / elapsed, 1)

    sample["net_rx_bps"] = rate("net_rx_bytes")
    sample["net_tx_bps"] = rate("net_tx_bytes")
    sample["disk_read_bps"] = rate("disk_read_bytes")
    sample["disk_write_bps"] = rate("disk_write_bytes")
    sample["disk_read_iops"] = rate("disk_read_req")
    sample["disk_write_iops"] = rate("disk_write_req")
    return sample


def collect_metrics() -> None:
    """One sampling pass: read libvirt counters for every RUNNING server and record a rate sample."""
    try:
        result = _rpc.call("conductor", "get_host_servers", {"host": COMPUTE_HOST}, timeout=10)
    except Exception as exc:
        log.warning("[metrics] could not fetch host servers from conductor: %s", exc)
        return
    servers = result.get("servers", [])

    live_ids = set()
    for server in servers:
        domain_name = server.get("libvirt_domain_name")
        if not domain_name or server.get("status") not in ("ACTIVE", "PAUSED"):
            continue
        server_id = server["id"]
        live_ids.add(server_id)
        try:
            raw = libvirt_driver.get_domain_raw_counters(domain_name, server.get("tap_name"))
        except Exception as exc:
            log.debug("[metrics] could not read counters for %s: %s", domain_name, exc)
            continue
        if raw is None:
            continue  # domain not active despite DB status

        with _metrics_lock:
            previous = _metrics_last_raw.get(server_id)
            sample = _compute_rate(raw, previous)
            _metrics_last_raw[server_id] = raw
            buf = _metrics_history.setdefault(server_id, deque(maxlen=METRICS_BUFFER_SIZE))
            buf.append(sample)

    # Drop buffers/raw-state for servers that are no longer live (deleted, stopped)
    # so memory doesn't grow unbounded across the worker's lifetime.
    with _metrics_lock:
        stale = set(_metrics_last_raw) - live_ids
        for server_id in stale:
            _metrics_last_raw.pop(server_id, None)


def get_metrics_history(server_id: str, since_epoch: float | None = None) -> list[dict]:
    """Return recorded samples for a server, optionally filtered to `timestamp >= since_epoch`."""
    with _metrics_lock:
        buf = _metrics_history.get(server_id)
        samples = list(buf) if buf else []
    if since_epoch is not None:
        samples = [s for s in samples if s["timestamp"] >= since_epoch]
    return samples


def collect_metrics_loop() -> None:
    """Background daemon loop — samples every METRICS_SAMPLE_INTERVAL seconds."""
    log.info("[metrics] instance monitoring loop started (interval=%ds, retention=%dh, buffer=%d samples/server)",
              METRICS_SAMPLE_INTERVAL, METRICS_RETENTION_HOURS, METRICS_BUFFER_SIZE)
    while True:
        time.sleep(METRICS_SAMPLE_INTERVAL)
        collect_metrics()


def handle_get_metrics(args: dict) -> dict:
    """RPC Call — return recorded monitoring samples for one server.

    Expected args:: {"server_id": "uuid", "since_epoch": 1234567890.0 (optional)}
    """
    server_id = args.get("server_id")
    if not server_id:
        return {"error": "server_id required"}
    samples = get_metrics_history(server_id, args.get("since_epoch"))
    return {"server_id": server_id, "samples": samples, "sample_interval": METRICS_SAMPLE_INTERVAL}


# ═══════════════════════════════════════════════════════════════════════════════
# HTTP helpers (for calling other services)
# ═══════════════════════════════════════════════════════════════════════════════

def _http_post(url: str, payload: dict, timeout: int = 60) -> dict | None:
    try:
        response = requests.post(url, json=payload, headers=internal_headers(), timeout=timeout)
        if response.status_code < 400:
            return response.json()
        log.warning("HTTP POST %s → %d: %s", url, response.status_code, response.text[:200])
    except Exception as exc:
        log.warning("HTTP POST %s failed: %s", url, exc)
    return None


def _http_delete(url: str, timeout: int = 20) -> None:
    try:
        resp = requests.delete(url, headers=internal_headers(), timeout=timeout)
        if resp.status_code >= 400:
            # Never swallow cleanup failures silently — a silent 401 here is
            # exactly how orphaned ports accumulated before /internal endpoints.
            log.warning("DELETE %s → HTTP %d: %s", url, resp.status_code, resp.text[:200])
    except Exception as exc:
        log.warning("DELETE %s failed: %s", url, exc)


def _port_is_gone(url: str) -> bool:
    """Ask networking once. True as well when it refuses: asking again would not help."""
    try:
        resp = requests.delete(url, headers=internal_headers(), timeout=20)
        if resp.status_code < 400 or resp.status_code == 404:
            return True
        problem, final = f"HTTP {resp.status_code}: {resp.text[:200]}", resp.status_code < 500
    except requests.RequestException as exc:
        problem, final = str(exc), False
    log.warning("DELETE %s failed: %s", url, problem)
    return final


def _delete_port(url: str) -> threading.Thread | None:
    """Delete a port of a server that goes away. Networking can be slow or out for a moment, when OVN has no leader; nobody
    asks for this port later, and one that stays keeps its address and its security groups. Asked again beside the queue: the
    next message of this node does not wait for it."""
    if _port_is_gone(url):
        return None

    def again() -> None:
        for pause in (3, 10, 30, 60):
            time.sleep(pause)
            if _port_is_gone(url):
                return
        log.error("%s is left behind: networking could not delete it", url)

    thread = threading.Thread(target=again, daemon=True, name="delete-port")
    thread.start()
    return thread


def _probe_block_store_url(base_url: str) -> str:
    """Find a reachable block-store-api URL from a set of candidates.

    When compute-worker runs in host network mode (network_mode: host),
    Docker service names are not resolvable. We try several candidates
    and return the first one that responds.
    """
    global _resolved_block_store_url
    if _resolved_block_store_url:
        return _resolved_block_store_url

    candidates = [
        base_url,                          # from env (may be 127.0.0.1 or docker name)
        "http://127.0.0.1:8004",           # host-mode direct
        "http://172.17.0.1:8004",          # Docker bridge gateway
    ]
    # Deduplicate while preserving order
    seen = set()
    unique = []
    for c in candidates:
        if c not in seen:
            seen.add(c)
            unique.append(c)

    for url in unique:
        try:
            r = requests.get(f"{url}/volume-types", timeout=3)
            if r.status_code < 500:
                log.info("block-store-api reachable at %s", url)
                _resolved_block_store_url = url
                return url
        except Exception as exc:
            log.debug("block-store-api not reachable at %s: %s", url, exc)
    log.warning("No block-store-api URL responded; defaulting to %s", base_url)
    _resolved_block_store_url = base_url
    return base_url


VOLUME_POLL_SECONDS = 5


class VolumeGone(Exception):
    """The root volume no longer exists: its server was deleted while the build waited for it."""


def _data_volume_moving(args: dict, block_store_url: str) -> str | None:
    """The id of a data volume of the build that is still `migrating` (copied to this node by a migrate with
    move_volumes), or None. A record that cannot be read does not hold the build: the reattach reports it."""
    for dv in args.get("_data_volumes") or []:
        try:
            r = requests.get(f"{_probe_block_store_url(block_store_url)}/internal/volumes/{dv['id']}", headers=internal_headers(), timeout=10)
            if r.status_code == 200 and r.json().get("status") == "migrating":
                return dv["id"]
        except Exception as exc:
            log.debug("Data volume %s poll failed: %s", dv.get("id"), exc)
    return None


def poll_root_volume(volume_id: str, block_store_url: str) -> dict | None:
    """One look at the root volume: its record once it is 'available', None while it is still being created.

    Volume creation is async (block-store-worker via RabbitMQ). compute-api dispatches build_instance immediately
    after POST /internal/volumes, so the volume is usually not there yet. handle_build_instance does not wait for it
    in a loop (see there).

    Raises RuntimeError if the volume is in error state, VolumeGone if it was deleted.
    """
    # Find the correct base URL (important when running in host network mode)
    url = f"{_probe_block_store_url(block_store_url)}/internal/volumes/{volume_id}"
    try:
        resp = requests.get(url, headers=internal_headers(), timeout=10)
        vol = resp.json() if resp.status_code == 200 else {}
    except Exception as exc:
        log.debug("Volume poll failed: %s", exc)
        return None
    if resp.status_code == 404:
        raise VolumeGone(volume_id)
    status = vol.get("status", "")
    if status == "available":
        log.info("Volume %s is ready at %s", volume_id, vol.get("path", ""))
        return vol
    if status == "error":
        raise RuntimeError(f"Volume {volume_id} entered error state: {vol.get('error_message', 'unknown')}")
    log.debug("Volume %s status=%s path=%r — waiting...", volume_id, status, vol.get("path", ""))
    return None



# ═══════════════════════════════════════════════════════════════════════════════
# Health check
# ═══════════════════════════════════════════════════════════════════════════════

def handle_health(args: dict) -> dict:
    """RPC Call — return worker health status."""
    kvm_available = Path("/dev/kvm").exists()
    tun_available = Path("/dev/net/tun").exists()
    qemu_img_available = tool_available("qemu-img")
    cloud_init_tool_available = tool_available("cloud-localds") or tool_available("genisoimage")
    ovs_available = tool_available("ovs-vsctl")
    br_int_exists = False
    if ovs_available:
        try:
            br_int_exists = succeeds(["ovs-vsctl", "br-exists", OVS_BRIDGE])
        except CommandError as exc:
            log.warning("could not check OVS bridge %s: %s", OVS_BRIDGE, exc)
    libvirt_connected = False
    libvirt_error = None
    try:
        conn = libvirt_driver.connect()
        conn.close()
        libvirt_connected = True
    except Exception as exc:
        libvirt_error = str(exc)
    return {
        "status": "ok",
        "service": "compute-worker",
        "libvirt_uri": LIBVIRT_URI,
        "libvirt_connected": libvirt_connected,
        "libvirt_error": libvirt_error,
        "kvm_available": kvm_available,
        "tun_available": tun_available,
        "ovs_available": ovs_available,
        "br_int_exists": br_int_exists,
        "qemu_img_available": qemu_img_available,
        "cloud_init_tool_available": cloud_init_tool_available,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# Lifecycle handlers (RPC Cast — no reply expected)
# ═══════════════════════════════════════════════════════════════════════════════

def handle_build_instance(args: dict) -> None:
    """Spawn a new VM via libvirt. Orchestrates full build flow."""
    server_id = args.get("id")
    root_volume_id = args.get("_root_volume_id")
    block_store_url = endpoint(args, "_block_store_url", "BLOCK_STORE_API_URL")
    try:
        # ── Wait for root volume to be ready (async creation race condition) ──
        # block-store-worker creates the LV asynchronously via RabbitMQ.
        # compute-api sends build_instance immediately after POST /internal/volumes,
        # so root_volume.path may be empty. Until the volume is available the build
        # goes back on the queue instead of waiting here.
        if root_volume_id:
            try:
                ready_volume = poll_root_volume(root_volume_id, block_store_url)
            except VolumeGone:
                log.warning("Root volume %s of %s is gone: the server was deleted while it was built; dropping the build", root_volume_id, server_id)
                return
            moving = None if ready_volume is None else _data_volume_moving(args, block_store_url)
            if ready_volume is None or moving:
                # Not ready. Do not wait in this handler: the consumer runs one handler at a time, so a build that sleeps
                # until a 10-minute image import ends stalls every other request for this node (delete, stop, console...).
                # Look again when the message comes round again. A data volume still being copied here (migrate with
                # move_volumes) waits the same way, so the build maps it from its new record.
                waiting_for = moving or root_volume_id
                deadline = args.setdefault("_volume_wait_deadline", time.time() + ROOT_VOLUME_WAIT_TIMEOUT)
                if time.time() > deadline:
                    raise RuntimeError(f"Timed out waiting for volume {waiting_for} to become available")
                time.sleep(VOLUME_POLL_SECONDS)
                _rpc.cast(host_queue("compute", COMPUTE_HOST), "build_instance", args)
                return
            # Inject the real path into args so worker.spawn_server can use it
            if args.get("root_volume") is not None:
                args["root_volume"]["path"] = ready_volume.get("path", "")
                # the limits of the volume's type, for the root disk's <iotune>; the key id of an encrypted one
                for key in ("max_iops", "max_throughput", "encryption_key_id"):
                    args["root_volume"][key] = ready_volume.get(key)
            else:
                args["root_volume"] = ready_volume
            # An LV on another storage node is reached over iSCSI: spawn_server gets the local block device.
            args["root_volume"]["host"] = ready_volume.get("host")
            args["root_volume"]["path"] = str(volume_manager.connect({**args["root_volume"], "volume_id": root_volume_id}, _rpc))

        result = worker.spawn_server(server_id, args)

        # Update server with hypervisor details (host, mac, tap, etc.)
        update_fields = {}
        for field in ("host", "instance_dir", "disk_path", "config_drive_path",
                      "libvirt_domain_name", "tap_name", "mac_address", "ip_address"):
            if field in result:
                update_fields[field] = result[field]

        # Attach root volume via block-store API
        if root_volume_id:
            bs_url = _probe_block_store_url(block_store_url)
            _http_post(
                f"{bs_url}/internal/volumes/{root_volume_id}/attach-server",
                {"server_id": server_id, "target_device": "sda"},
            )

        # Reattach data volumes if present
        data_volumes = args.get("_data_volumes", [])
        if data_volumes and result.get("libvirt_domain_name"):
            bs_url = _probe_block_store_url(block_store_url)
            for dv in data_volumes:
                vol_id = dv["id"]
                try:
                    vol_resp = requests.get(f"{bs_url}/internal/volumes/{vol_id}", headers=internal_headers(), timeout=10)
                    if vol_resp.status_code == 200:
                        vol_info = vol_resp.json()
                        conn_path = str(volume_manager.connect({**vol_info, "volume_id": vol_id}, _rpc))
                        target_dev = (dv.get("target_device") or vol_info.get("target_device") or "sdb").split("/")[-1]
                        secret = volume_manager.luks_secret_for(vol_info)  # an encrypted volume is unlocked again on the new node
                        libvirt_driver.attach_disk(result["libvirt_domain_name"], conn_path, target_dev=target_dev, serial=vol_id,
                                                   **volume_manager.qos_limits(vol_info), **({"encryption_secret": secret} if secret else {}))
                        _http_post(f"{bs_url}/internal/volumes/{vol_id}/attach-server", {"server_id": server_id, "target_device": target_dev})
                except Exception as exc:
                    log.error("Failed to reattach data volume %s to VM %s: %s", vol_id, server_id, exc)

        # A SHUTOFF server was only defined (spawn_server does not start it), so there is nothing to power off here
        target_status = args.get("_target_status", "ACTIVE")

        # Set status via conductor
        update_fields["status"] = target_status
        update_fields["error_message"] = None
        conductor_update_server(server_id, update_fields)
        _notify_action_finish(server_id, "success")

        log.info("VM %s spawned successfully", server_id)

    except Exception as exc:
        log.error("Failed to spawn VM %s: %s", server_id, exc, exc_info=True)
        if root_volume_id:
            _disconnect_volume(root_volume_id, (args.get("root_volume") or {}).get("host"))  # a leftover session keeps the LV busy
        conductor_mark_error(server_id, str(exc))
        _notify_action_finish(server_id, "error", str(exc))


def handle_delete_instance(args: dict) -> None:
    """Destroy a VM and clean up resources."""
    server_id = args.get("id")
    args.get("_original_name", "")
    keep_root_volume = args.get("_keep_root_volume", False)
    root_volume_id = args.get("_root_volume_id")
    port_id = args.get("_port_id")
    extra_port_ids = args.get("_extra_port_ids", "")
    block_store_url = endpoint(args, "_block_store_url", "BLOCK_STORE_API_URL")
    networking_url = endpoint(args, "_networking_url", "NETWORKING_API_URL")

    try:
        # 1. Destroy libvirt domain
        try:
            worker.delete_server(server_id, args)
        except Exception as exc:
            log.warning("Worker delete for %s: %s", server_id, exc)

        # 2. Release volumes via block-store API (use probed URL for host network mode)
        bs_url = _probe_block_store_url(block_store_url)
        _wait_for_volume_copies(server_id, bs_url)
        released = _http_post(f"{bs_url}/servers/{server_id}/volumes/detach-all", {}) or {}
        for volume in released.get("detached", []):
            _disconnect_volume(volume["id"], volume.get("host"))
        if root_volume_id:   # (the secrets of encrypted disks went with the domain, see worker.delete_server)
            _disconnect_volume(root_volume_id, _volume_host(bs_url, root_volume_id))
        if root_volume_id and not keep_root_volume:
            _http_delete(f"{bs_url}/internal/volumes/{root_volume_id}")

        # 3. Delete ports via networking API (internal endpoint — no auth,
        #    same service-to-service pattern as block-store's /internal/volumes)
        port_ids = [port_id] if port_id else []
        if extra_port_ids:
            port_ids.extend([p for p in extra_port_ids.split(",") if p.strip()])
        for pid in port_ids:
            if pid:
                _delete_port(f"{networking_url}/internal/ports/{pid}?device_id={server_id}")   # one that was there before the server stays

        # 4. Update status via conductor
        conductor_update_server(server_id, {
            "status": "DELETED",
        })
        _notify_action_finish(server_id, "success")

        log.info("VM %s deleted successfully", server_id)

    except Exception as exc:
        log.error("Failed to delete VM %s: %s", server_id, exc, exc_info=True)
        conductor_mark_error(server_id, f"delete failed: {exc}")
        _notify_action_finish(server_id, "error", f"delete failed: {exc}")


def handle_relocate_out(args: dict) -> None:
    """Cold migrate, source side: drop the domain and the iSCSI session, free the volume, then cast the build to the target."""
    server_id, root_volume_id = args.get("id"), args.get("_root_volume_id")
    block_store_url = endpoint(args, "_block_store_url", "BLOCK_STORE_API_URL")  # before the domain is dropped
    try:
        worker.delete_server(server_id, args)
        bs_url = _probe_block_store_url(block_store_url)
        _wait_for_volume_copies(server_id, bs_url)
        if root_volume_id:
            _disconnect_volume(root_volume_id, _volume_host(bs_url, root_volume_id))
        _http_post(f"{bs_url}/servers/{server_id}/volumes/detach-all", {})
        for volume_id in args.get("_move_volumes") or []:   # migrate with move_volumes: the target node copies them;
            # a refusal is logged by _http_post and the volume stays here, reached over iSCSI from the target
            _http_post(f"{bs_url}/internal/volumes/{volume_id}/move-to-node", {"node": args["_move_node"], "server_id": server_id})
        _rpc.cast(host_queue("compute", args["_target_host"]), "build_instance", args["_build"])
    except Exception as exc:
        log.error("relocate_out %s failed: %s", server_id, exc, exc_info=True)
        conductor_mark_error(server_id, f"migrate failed: {exc}")
        _notify_action_finish(server_id, "error", f"migrate failed: {exc}")


def _simple_action(method_name: str, success_status: str, args: dict) -> None:
    """Generic handler for simple lifecycle actions (start/stop/etc.)."""
    server_id = args.get("id")
    try:
        fn = getattr(worker, method_name)
        fn(args)
        conductor_update_server(server_id, {"status": success_status, "error_message": None})
        _notify_action_finish(server_id, "success")
        log.info("%s %s → %s", method_name, server_id, success_status)
    except Exception as exc:
        log.error("%s %s failed: %s", method_name, server_id, exc, exc_info=True)
        conductor_mark_error(server_id, str(exc))
        _notify_action_finish(server_id, "error", str(exc))


def handle_start(args: dict) -> None:
    _simple_action("start_server", "ACTIVE", args)

def handle_stop(args: dict) -> None:
    _simple_action("stop_server", "SHUTOFF", args)

def handle_reboot(args: dict) -> None:
    _simple_action("reboot_server", "ACTIVE", args)

def handle_pause(args: dict) -> None:
    _simple_action("pause_server", "PAUSED", args)

def handle_trigger_crash_dump(args: dict) -> None:
    """The status stays: a guest that refuses the NMI is no broken server."""
    server_id = args.get("id")
    try:
        worker.trigger_crash_dump(args)
        log.info("NMI sent to %s", server_id)
        _notify_action_finish(server_id, "success", action="trigger-crash-dump")
    except Exception as exc:
        log.error("trigger_crash_dump %s failed: %s", server_id, exc, exc_info=True)
        _notify_action_finish(server_id, "error", str(exc), action="trigger-crash-dump")

def handle_resume(args: dict) -> None:
    _simple_action("resume_server", "ACTIVE", args)

def handle_suspend(args: dict) -> None:
    _simple_action("suspend_server", "SUSPENDED", args)

def handle_unsuspend(args: dict) -> None:
    _simple_action("unsuspend_server", "ACTIVE", args)

def handle_resize(args: dict) -> None:
    # a resize waits for confirmResize or revertResize; the revert is a resize back and ends the matter
    _simple_action("resize_server", args.get("_target_status", "ACTIVE") if args.get("_revert") else "VERIFY_RESIZE", args)


def handle_rebuild(args: dict) -> None:
    server_id = args.get("id")
    try:
        worker.rebuild_server(server_id, args)
        conductor_update_server(server_id, {"status": "ACTIVE", "error_message": None})
    except Exception as exc:
        log.error("rebuild %s failed: %s", server_id, exc, exc_info=True)
        conductor_mark_error(server_id, str(exc))


def handle_rescue(args: dict) -> None:
    server_id = args.get("id")
    try:
        worker.rescue_server(server_id, args)
        # status stays RESCUE (already set by API)
        log.info("rescue %s done", server_id)
    except Exception as exc:
        log.error("rescue %s failed: %s", server_id, exc, exc_info=True)
        conductor_mark_error(server_id, str(exc))


def handle_unrescue(args: dict) -> None:
    server_id = args.get("id")
    try:
        worker.unrescue_server(server_id, args)
        conductor_update_server(server_id, {"status": "ACTIVE", "error_message": None})
    except Exception as exc:
        log.error("unrescue %s failed: %s", server_id, exc, exc_info=True)
        conductor_mark_error(server_id, str(exc))


def handle_set_password(args: dict) -> None:
    server_id = args.get("id")
    try:
        worker.set_server_password(args)
        log.info("password set for %s", server_id)
    except Exception as exc:
        log.error("set_password %s failed: %s", server_id, exc, exc_info=True)


# ═══════════════════════════════════════════════════════════════════════════════
# RPC Call handlers (synchronous — must return a reply)
# ═══════════════════════════════════════════════════════════════════════════════

def handle_get_logs(args: dict) -> dict:
    """RPC Call — return console log output."""
    return worker.get_server_logs(args)


def handle_get_console_info(args: dict) -> dict:
    """RPC Call — return VNC console info."""
    domain = args.get("libvirt_domain_name")
    if not domain:
        return {"error": "server has no libvirt domain"}
    try:
        scheme = "https" if console_proxy.tls_files() else "http"  # the proxy serves https when it has a certificate and a key
    except ValueError:  # one of the two only: the proxy does not start, so the link scheme does not matter
        scheme = "http"
    return {**libvirt_driver.vnc_info(domain), "host": COMPUTE_HOST, "proxy_host": CONSOLE_PROXY_HOST, "proxy_scheme": scheme,
            "domain": domain}   # the console token is bound to this libvirt domain and its port


# ═══════════════════════════════════════════════════════════════════════════════
# Volume/Port hotplug handlers (RPC Cast)
# ═══════════════════════════════════════════════════════════════════════════════

def _volume_info(bs_url: str, volume_id: str) -> dict:
    """block-store's internal record of a volume (with the key id of an encrypted one); {} when it cannot be read."""
    try:
        return requests.get(f"{bs_url}/internal/volumes/{volume_id}", headers=internal_headers(), timeout=10).json() or {}
    except (requests.RequestException, ValueError) as exc:
        log.warning("could not look up volume %s: %s", volume_id, exc)
        return {}


def _volume_host(bs_url: str, volume_id: str) -> str | None:
    return _volume_info(bs_url, volume_id).get("host")


def _disconnect_volume(volume_id: str, host: str | None) -> None:
    """Drop the iSCSI session of a volume left behind by a deleted VM (no-op for local volumes)."""
    try:
        volume_manager.disconnect(volume_id, host, _rpc)
    except Exception as exc:  # best-effort: the VM is already gone; a stale session must not block the delete
        log.warning("could not disconnect volume %s: %s", volume_id, exc)


def handle_attach_volume(args: dict) -> None:
    server_id = args.get("id")
    try:
        volume_manager.attach_volume(args, _rpc)
        log.info("volume attached to %s", server_id)
    except Exception as exc:
        log.error("attach_volume %s failed: %s", server_id, exc, exc_info=True)


# Online volume migrations copying now (or done since): volume id -> (server id, thread).
_volume_copies: dict[str, tuple[str | None, threading.Thread]] = {}
_volume_copies_lock = threading.Lock()
VOLUME_COPY_STOP_SECONDS = 90     # how long a delete waits for the copy of a destroyed guest to give up
VOLUME_SETTLE_SECONDS = 30        # ... and then for block-store to take the volume out of `migrating`
CANCEL_KEEP_SECONDS = 3600        # a cancel that no copy has picked up by then is dropped
# Online volume migrations cancelled on request: volume id -> time.monotonic() of the request. A copy asks at every poll
# and drops the entry when it ends, so the next move of the volume is not touched.
_cancelled_copies: dict[str, float] = {}


def handle_cancel_volume_migration(args: dict) -> None:
    """Cast from block-store (`os-migrate_volume_cancel`): stop the copy of this volume before its pivot. The copy may not
    have started yet (block-store's worker is still making the new volume); it then stops at its start."""
    volume_id = args.get("volume_id")
    if not volume_id:
        log.warning("cancel_volume_migration without a volume_id; ignored")
        return
    with _volume_copies_lock:
        _cancelled_copies[volume_id] = time.monotonic()
    log.info("cancel requested for the online migration of volume %s", volume_id)


def _cancel_requested(volume_id: str) -> bool:
    with _volume_copies_lock:
        asked = _cancelled_copies.get(volume_id)
        if asked is not None and time.monotonic() - asked > CANCEL_KEEP_SECONDS:
            del _cancelled_copies[volume_id]
            return False
        return asked is not None


def handle_migrate_attached_volume(args: dict) -> None:
    """Cast from block-store: move an attached volume to its new volume while the guest runs.

    A copy can take hours, so it runs in its own thread: the consumer runs one handler at a time, and the broker redelivers
    a message that is held too long. The journal lets a restarted worker finish what this one acknowledged."""
    volume_id = (args.get("volume") or {}).get("volume_id")
    try:
        with _volume_copies_lock:
            running = _volume_copies.get(volume_id)
            if running and running[1].is_alive():
                log.warning("migrate_attached_volume: volume %s is already being copied; ignoring", volume_id)
                return
            volume_manager.journal(args)
            for done in [vid for vid, (_server, thread) in _volume_copies.items() if not thread.is_alive()]:
                del _volume_copies[done]
            thread = threading.Thread(target=_copy_volume, args=(args,), name=f"volume-copy-{str(volume_id)[:8]}", daemon=True)
            _volume_copies[volume_id] = (args.get("id"), thread)
            thread.start()
    except Exception as exc:
        log.error("migrate_attached_volume %s could not start: %s", args.get("id"), exc, exc_info=True)
        try:
            volume_manager.report_migration_failure(args, _rpc, str(exc))   # else the volume stays `migrating` for ever
        except Exception as report_exc:
            log.error("could not report the failure to block-store: %s", report_exc)


def _copy_volume(args: dict) -> None:
    volume_id = (args.get("volume") or {}).get("volume_id")
    rpc = RPCClient(RABBITMQ_URL)   # its own client: RPCClient.call holds the client's lock while it waits for a reply
    try:
        try:
            volume_manager.migrate_attached_volume(args, rpc, update_server=conductor_update_server,
                                                   should_stop=lambda: _cancel_requested(volume_id))
        except Exception as exc:
            log.error("migrate_attached_volume %s failed: %s", args.get("id"), exc, exc_info=True)
            if (volume_manager.journaled(volume_id) or {}).get("_pivoting"):
                # the guest may be on the new volume: an abort would delete it
                log.error("volume %s: keeping its journal; the worker finishes the migration at its next start", volume_id)
                return
            volume_manager.report_migration_failure(args, rpc, str(exc))
        volume_manager.forget(volume_id)
    except Exception as report_exc:
        log.error("could not report the migration of volume %s to block-store: %s", volume_id, report_exc)
    finally:
        with _volume_copies_lock:
            _cancelled_copies.pop(volume_id, None)
        try:
            rpc.close()
        except Exception as exc:  # best-effort: the migration is over either way
            log.debug("volume migration: closing its RPC client failed: %s", exc)


def _server_hosts() -> dict[str, str | None] | None:
    """Server id -> host, from compute-api; None when it does not answer."""
    for _attempt in range(30):
        try:
            resp = requests.get(f"{catalog.url('compute').rstrip('/')}/internal/servers", headers=internal_headers(), timeout=5)
            if resp.status_code == 200:
                return {s["id"]: s.get("host") for s in resp.json().get("servers", [])}
            log.warning("compute-api answered %s", resp.status_code)
        except Exception as exc:
            log.warning("cannot ask compute-api about its servers: %s", exc)
        time.sleep(2)
    return None


def resume_volume_migrations() -> None:
    """At worker start: finish the copies a previous run left in the journal.

    Only for servers that are still here. One that was evacuated meanwhile was rebuilt from the old volume: switching its
    record to the new one would hand it a stale disk."""
    entries = volume_manager.pending()
    if not entries:
        return
    hosts = _server_hosts()
    if hosts is None:
        log.error("%d volume migration(s) are not resumed: compute-api does not answer; restart this worker once it does", len(entries))
        return
    for entry in entries:
        volume_id, server_id = (entry.get("volume") or {}).get("volume_id"), entry.get("id")
        if server_id in hosts and hosts[server_id] in (None, COMPUTE_HOST, "single-node"):
            log.warning("resuming the migration of volume %s", volume_id)
            handle_migrate_attached_volume(entry)
            continue
        try:
            if entry.get("_pivoting"):
                log.error("volume %s: server %s is no longer on this node, and the copy may have switched; leaving the record "
                          "and both volumes as they are (old %s, new %s)", volume_id, server_id,
                          entry["volume"].get("path"), entry["new_volume"].get("path"))
            else:
                volume_manager.report_migration_failure(entry, _rpc, f"server {server_id} is no longer on {COMPUTE_HOST}")
            volume_manager.forget(volume_id)
        except Exception as exc:
            log.error("could not settle the journal of volume %s: %s", volume_id, exc)


def _wait_for_volume_copies(server_id: str, bs_url: str) -> None:
    """Call after the guest is destroyed and before its volumes are released: its running copies fail by themselves, and
    releasing a volume that is still `migrating` would race with what they report."""
    with _volume_copies_lock:
        copies = [(vid, thread) for vid, (server, thread) in _volume_copies.items() if server == server_id]
    for volume_id, thread in copies:
        thread.join(VOLUME_COPY_STOP_SECONDS)
        deadline = time.monotonic() + VOLUME_SETTLE_SECONDS
        while time.monotonic() < deadline:
            try:
                reply = requests.get(f"{bs_url}/internal/volumes/{volume_id}", headers=internal_headers(), timeout=10)
                if reply.status_code != 200 or reply.json().get("status") != "migrating":
                    break
            except (requests.RequestException, ValueError) as exc:
                log.warning("could not read volume %s: %s", volume_id, exc)
            time.sleep(1)


def handle_guest_disk_size(args: dict) -> dict:
    """Call from block-store's worker: the bytes the guest sees of an attached disk (an encrypted copy must match them)."""
    target = args.get("target_dev") or volume_manager._target_dev(args["volume_id"])
    return {"bytes": libvirt_driver.disk_size(args["libvirt_domain_name"], target)}


def handle_set_disk_qos(args: dict) -> None:
    """Cast from block-store when a volume type's limits changed: re-throttle the attached disk of this server."""
    domain, volume_id = args.get("libvirt_domain_name"), args.get("volume_id")
    if not domain:
        log.warning("set_disk_qos for %s: the server has no libvirt domain", args.get("id"))
        return
    target = args.get("target_dev") or volume_manager._target_dev(volume_id)
    try:
        libvirt_driver.set_disk_iotune(domain, target, max_iops=args.get("max_iops"), max_throughput=args.get("max_throughput"))
        log.info("disk %s of %s throttled: iops=%s MB/s=%s", target, domain, args.get("max_iops"), args.get("max_throughput"))
    except Exception as exc:
        log.error("set_disk_qos %s on %s failed: %s", target, domain, exc)


def handle_detach_volume(args: dict) -> None:
    server_id = args.get("id")
    try:
        volume_manager.detach_volume(args, _rpc)
        log.info("volume detached from %s", server_id)
    except Exception as exc:
        log.error("detach_volume %s failed: %s", server_id, exc, exc_info=True)


def handle_attach_port(args: dict) -> None:
    server_id = args.get("id")
    data = dict(args)
    data["id"] = server_id
    try:
        worker.attach_port(data)
        log.info("port attached to %s", server_id)
    except Exception as exc:
        log.error("attach_port %s failed: %s", server_id, exc, exc_info=True)


def handle_detach_port(args: dict) -> None:
    server_id = args.get("id")
    data = dict(args)
    data["id"] = server_id
    try:
        worker.detach_port(data)
        log.info("port detached from %s", server_id)
    except Exception as exc:
        log.error("detach_port %s failed: %s", server_id, exc, exc_info=True)
    if (url := args.get("_networking_url")) and (pid := (args.get("port") or {}).get("id")):   # now another server can have it
        _delete_port(f"{url}/internal/ports/{pid}/binding?device_id={server_id}")


def handle_shelve(args: dict) -> None:
    """Shelve (offload) a server: drop its domain, its taps and the volume sessions on this node. The volumes stay
    attached to the server record, so unshelve finds them there and builds the domain again on whichever node placement
    picks."""
    server_id = args.get("id")
    block_store_url = endpoint(args, "_block_store_url", "BLOCK_STORE_API_URL")  # before the domain is dropped
    try:
        worker.delete_server(server_id, args)
        bs_url = _probe_block_store_url(block_store_url)
        for volume_id in args.get("_volume_ids") or [args.get("_root_volume_id")]:
            if volume_id:
                _disconnect_volume(volume_id, _volume_host(bs_url, volume_id))
        conductor_update_server(server_id, {"status": "SHELVED_OFFLOADED", "error_message": None})
        _notify_action_finish(server_id, "success", action="shelve")
        log.info("shelve: server %s is SHELVED_OFFLOADED", server_id)
    except Exception as exc:
        log.error("shelve %s failed: %s", server_id, exc, exc_info=True)
        conductor_mark_error(server_id, f"shelve failed: {exc}")
        _notify_action_finish(server_id, "error", f"shelve failed: {exc}", action="shelve")


def handle_prefetch_image(args: dict) -> dict:
    image_ref = args.get("image_id") or args.get("image_ref")
    if not image_ref:
        return {"status": "error", "message": "image_id required"}
    try:
        from .image_manager import fetch_image_meta, download_image
        meta = fetch_image_meta(image_ref)
        path = download_image(meta)
        log.info("Prefetched image %s to local cache: %s", image_ref, path)
        return {"status": "cached", "image_id": image_ref, "path": str(path)}
    except Exception as exc:
        log.error("Failed to prefetch image %s: %s", image_ref, exc)
        return {"status": "error", "message": str(exc)}


def handle_live_migrate(args: dict) -> None:
    """Cast from compute-api: live-migrate a running server from this node to args["_target_host"].

    The consumer runs one handler at a time and a migration can take up to LIVE_MIGRATION_TIMEOUT, so it runs in its
    own thread and reports through the conductor and the action log. It gets its own RPC client: RPCClient.call holds
    the client's lock while it waits for the reply, which would stall every cast of this worker meanwhile."""
    def migrate() -> None:
        rpc = RPCClient(RABBITMQ_URL)
        try:
            live_migration.run(args, rpc, update_server=conductor_update_server, notify=_notify_action_finish)
        finally:
            try:
                rpc.close()
            except Exception as exc:  # best-effort: the migration is over either way
                log.debug("live migration: closing its RPC client failed: %s", exc)

    server_id = args.get("id") or args.get("server_id")
    threading.Thread(target=migrate, name=f"live-migrate-{str(server_id)[:8]}", daemon=True).start()


def handle_live_migrate_prepare(args: dict) -> dict:
    """RPC Call from the source worker: get this node ready to receive the domain."""
    return live_migration.prepare(args, _rpc)


def handle_live_migrate_finish(args: dict) -> dict:
    """RPC Call from the source worker: the domain runs here, bind its taps to OVN."""
    return live_migration.finish(args)


def handle_live_migrate_rollback(args: dict) -> dict:
    """RPC Call from the source worker: the migration failed, undo prepare."""
    return live_migration.rollback(args, _rpc)


# ═══════════════════════════════════════════════════════════════════════════════
# Handler dispatch table
# ═══════════════════════════════════════════════════════════════════════════════

HANDLERS = {
    # Lifecycle (Cast)
    "build_instance":   handle_build_instance,
    "delete_instance":  handle_delete_instance,
    "relocate_out":     handle_relocate_out,
    "start":            handle_start,
    "stop":             handle_stop,
    "reboot":           handle_reboot,
    "pause":            handle_pause,
    "resume":           handle_resume,
    "trigger_crash_dump": handle_trigger_crash_dump,
    "suspend":          handle_suspend,
    "unsuspend":        handle_unsuspend,
    "resize":           handle_resize,
    "rebuild":          handle_rebuild,
    "rescue":           handle_rescue,
    "unrescue":         handle_unrescue,
    "set_password":     handle_set_password,
    "shelve":           handle_shelve,
    "prefetch_image":   handle_prefetch_image,
    "live_migrate":     handle_live_migrate,
    # Call (sync reply)
    "health":           handle_health,
    "get_logs":         handle_get_logs,
    "get_console_info": handle_get_console_info,
    "get_metrics":      handle_get_metrics,
    "live_migrate_prepare":  handle_live_migrate_prepare,
    "live_migrate_finish":   handle_live_migrate_finish,
    "live_migrate_rollback": handle_live_migrate_rollback,
    # Hotplug (Cast)
    "attach_volume":    handle_attach_volume,
    "detach_volume":    handle_detach_volume,
    "migrate_attached_volume": handle_migrate_attached_volume,
    "cancel_volume_migration": handle_cancel_volume_migration,
    "guest_disk_size":  handle_guest_disk_size,
    "set_disk_qos":     handle_set_disk_qos,
    "freeze_guest":     guest_freeze.freeze,
    "thaw_guest":       guest_freeze.thaw,
    "start_disk_backup":  disk_backup.start,
    "disk_backup_status": disk_backup.status,
    "attach_port":      handle_attach_port,
    "detach_port":      handle_detach_port,
}



# ═══════════════════════════════════════════════════════════════════════════════
# Entry point
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    log.info("=" * 60)
    log.info("cloudx Compute Worker starting (AMQP consumer)")
    log.info("  RabbitMQ: %s", RABBITMQ_URL.split("@")[-1])
    log.info("  Libvirt:  %s", LIBVIRT_URI)
    log.info("  Handlers: %s", ", ".join(HANDLERS.keys()))
    log.info("=" * 60)

    # Wait for RabbitMQ to be ready
    for attempt in range(30):
        try:
            _rpc._ensure_connection()
            log.info("RabbitMQ connection OK")
            break
        except Exception as exc:
            log.warning("Waiting for RabbitMQ (%d/30): %s", attempt + 1, exc)
            time.sleep(2)
    else:
        log.error("Could not connect to RabbitMQ after 30 attempts")
        sys.exit(1)

    reconcile_stale_domains()   # before a build of the same server can arrive: ha-api may have moved it and an admin wants it back
    recover_migrating_servers()
    resume_volume_migrations()

    threading.Thread(target=sync_power_states_loop, daemon=True).start()
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    threading.Thread(target=collect_metrics_loop, daemon=True).start()
    threading.Thread(target=placement_registration_loop, daemon=True).start()
    threading.Thread(target=placement_report_loop, daemon=True).start()

    # Own queue for what the API addresses to this node + the shared queue (messages for servers without a known host)
    consumer = RPCConsumer(
        queue_name=host_queue("compute", COMPUTE_HOST),
        extra_queues=("compute",),
        handlers=HANDLERS,
        rabbitmq_url=RABBITMQ_URL,
    )
    consumer.run()


if __name__ == "__main__":
    main()
