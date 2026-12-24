"""Instance HA monitor: decide with shared.ha_logic, act through the compute and block-store APIs."""
from __future__ import annotations

import logging
from datetime import datetime

import requests
from sqlalchemy import select

from shared import catalog
from shared.internal import internal_headers
from shared.ha_logic import SHARED_CEPH, SHARED_NFS, is_stale, next_state

from . import recovery, segments
from .models import Host, Segment, alive_at

log = logging.getLogger("ha-api")
SERVICES = {"compute": "compute", "block": "volume"}
POLL = 10     # seconds between cycles
BUSY = 2      # the same while a host is recovered
REFENCE = 30  # seconds between two times the block of a host fenced at the NFS server is put back
CONFIRM = 30  # a suspect host must still be silent this long after it was first flagged
PRUNE = 600   # seconds between two looks for protected servers that are deleted
FENCE_WAIT = 30  # block-store gives its worker this long for one volume


class Failure(RuntimeError):
    cut = False  # a fence that failed: some of the disks are cut off all the same, or may be


def _reason(r) -> str | None:
    try:
        detail = r.json().get("detail")
    except (ValueError, AttributeError):
        return None
    detail = detail.get("message") if isinstance(detail, dict) else detail
    return detail[:300] if isinstance(detail, str) else None


class Api:
    """Internal-token client. Tests replace this with a fake."""

    def call(self, svc, method, path, body=None, timeout=10):
        r = requests.request(method, catalog.url(SERVICES[svc]) + path, headers=internal_headers(), json=body, timeout=timeout)
        if r.status_code >= 400:
            log.warning("%s %s%s -> %s %s", method, svc, path, r.status_code, r.text[:300])
            raise Failure(_reason(r) or f"the {svc} service answered {r.status_code}")
        return r.json() if r.content else {}

    def servers(self) -> list[dict]:
        return self.call("compute", "GET", "/internal/servers")["servers"]

    def server(self, sid: str) -> dict:
        return self.call("compute", "GET", f"/servers/{sid}")

    def is_gone(self, sid: str) -> bool:
        r = requests.get(f"{catalog.url('compute')}/servers/{sid}", headers=internal_headers(), timeout=10)
        return r.status_code == 404 or (r.status_code == 200 and r.json().get("status") == "DELETED")

    def volumes(self) -> dict[str, list[tuple[str, str | None]]]:
        """For each server its volumes (root included) with their hosts. A Ceph or NFS volume has no host: that is
        SHARED_CEPH or SHARED_NFS here; an LVM volume without a host has None."""
        shared, out = {"ceph": SHARED_CEPH, "nfs": SHARED_NFS}, {}
        for v in self.call("block", "GET", "/volumes")["items"]:
            if v.get("attached_to_server_id"):
                out.setdefault(v["attached_to_server_id"], []).append((v["id"], v.get("host") or shared.get((v.get("backend") or "").lower())))
        return out

    def server_volume_hosts(self, sid: str) -> list[str | None]:
        """[] means unknown."""
        return [where for _, where in self.volumes().get(sid, [])]

    def force_down(self, host: str) -> None:
        self.call("compute", "PUT", f"/os-services/{host}", {"forced_down": True})

    def force_up(self, host: str) -> None:
        self.call("compute", "PUT", f"/os-services/{host}", {"forced_down": False})

    def fence(self, iqn: str, volume_ids: list[str], address: str | None = None) -> dict[str, str]:
        """Cut the dead node off the volumes. Raises when any of them could not be fenced; returns {volume id: result}
        for the volumes where nothing was cut: `no-watcher` (a Ceph image no client had open: a powered-off node, or a
        watch that has expired), `no-client` (an NFS volume: the node is blocked at the NFS server but had no client
        there) and `no-fence` (an NFS volume with no NFS fence worker or no node address: only the image lock and the
        watchdog guard it). `address` is the node's IP, which the NFS fence needs."""
        body = {"initiator_iqn": iqn, "volume_ids": volume_ids} | ({"node_address": address} if address else {})
        try:
            res = self.call("block", "POST", "/internal/fence", body, timeout=FENCE_WAIT * len(volume_ids) + 10)["results"]
        except requests.ConnectTimeout:
            raise
        except Exception as exc:  # no answer does not say that nothing was cut off
            failure = Failure(str(exc))
            failure.cut = True
            raise failure from exc
        bad = {k: v for k, v in res.items() if v not in ("ok", "no-watcher", "no-client", "no-fence")}
        if bad:
            failure = Failure(f"fence failed: {bad}")
            failure.cut = any(v in ("ok", "no-client") for v in res.values())
            raise failure
        return {k: v for k, v in res.items() if v != "ok"}

    def unfence(self, address: str) -> str:
        """Let a node that was blocked at the NFS server reach it again. Raises Failure when that did not work."""
        return self.call("block", "POST", "/internal/unfence", {"address": address}).get("result", "ok")

    def refence(self, address: str) -> str:
        """Put the block of a node that stays fenced at the NFS server back (the server may have lost it by rebooting).
        Raises Failure when that did not work."""
        return self.call("block", "POST", "/internal/refence", {"address": address}).get("result", "ok")

    def evacuate(self, sid: str, hosts: list[str] | None = None) -> None:
        """`hosts`: the ones it may go to."""
        self.call("compute", "POST", f"/servers/{sid}/evacuate", {"hosts": hosts} if hosts else None, timeout=60)  # it picks a host and reads every port first

    def reserve(self, host: str) -> None:
        """No new server is placed on it. Nor by a recovery, before open()."""
        self.call("compute", "PUT", f"/os-services/{host}", {"disabled": True, "disabled_reason": "reserved for recoveries (ha)"})

    def open(self, host: str) -> None:
        self.call("compute", "PUT", f"/os-services/{host}", {"disabled": False})

    def disabled_for(self, host: str) -> str | None:
        """The reason why the host is out of scheduling ("" when none was given), None when it is not."""
        return next((s.get("disabled_reason") or "" for s in self.call("compute", "GET", "/os-services")["services"]
                     if s["host"] == host and s["status"] == "disabled"), None)

    def close(self, host: str, reason: str) -> None:
        """Out of scheduling, until open()."""
        self.call("compute", "PUT", f"/os-services/{host}", {"disabled": True, "disabled_reason": reason[:200]})

    def server_status(self, sid: str) -> str:
        return self.server(sid).get("status", "")


_refenced: dict[str, datetime] = {}  # host -> when its block was last put back


def keep_blocked(api, h, now: datetime) -> None:
    """A host that stays fenced at the NFS server is cut off there for as long as it is fenced. The block lives in the
    kernel of the NFS server and is gone after its reboot, so it is put back every REFENCE seconds. A failure is only
    logged: the next round tries again, and nothing about the host changes."""
    last = _refenced.get(h.host)
    if last and (now - last).total_seconds() < REFENCE:
        return
    _refenced[h.host] = now
    try:
        api.refence(h.address)
    except Exception as exc:  # best-effort: the NFS server's worker may be down for a while; retried in REFENCE seconds
        log.warning("could not put the NFS block of %s (%s) back: %s", h.host, h.address, exc)


_pruned: datetime | None = None


def prune(db, api, now: datetime) -> None:
    global _pruned
    if _pruned and 0 <= (now - _pruned).total_seconds() < PRUNE:
        return
    _pruned = now
    try:
        recovery.forget_deleted(db, api)
    except Exception as exc:  # best-effort: looked for again in PRUNE seconds
        db.rollback()
        log.warning("could not look for deleted servers among the protected ones: %s", exc)


def cycle(db, api, now: datetime, leading=lambda: True) -> bool:
    """One look at every host; True while one is recovered. `leading` says whether this instance still runs the monitor."""
    hosts = db.scalars(select(Host).order_by(Host.host)).all()
    # Hosts that are all silent at once did not all die: it is ha-api that nobody reaches. Their servers still run, and
    # cutting them off from their disks would stop the whole cloud.
    alone = all(is_stale(alive_at(h), now) for h in hosts if not h.maintenance)
    for h in hosts:
        stale = is_stale(alive_at(h), now)
        if h.state == "fenced":
            if h.nfs_blocked and h.address:
                keep_blocked(api, h, now)
        elif h.state == "down":
            recovery.look_again(db, api, h, now)
        elif h.state != "recovering" and not h.maintenance:
            _watch(db, h, stale, alone, now)
            if h.state == "up":
                check_health(db, api, h, now)
        if h.state == "recovering":
            recovery.step(db, api, h, now, leading)
    busy = any(h.state == "recovering" for h in hosts)
    if not busy:
        prune(db, api, now)
    return busy


CLOSED = "ha: "   # begins the reason of a host that the monitor took out of scheduling


def check_health(db, api, h, now: datetime) -> None:
    """A node that is there, but on which something does not work, gets no new servers. Its guests are not touched."""
    faults = [h.reported] if h.reported and h.watchdog_at and not is_stale(h.watchdog_at, now) else []
    if is_stale(h.last_seen, now) and "cloudx-compute-worker" not in (h.reported or ""):
        faults.append("cloudx-compute-worker is silent")
    before, h.faults = h.faults, "; ".join(faults) or None
    db.commit()
    if h.faults and not before:
        log.warning("%s is closed to new servers: %s", h.host, h.faults)
        recovery.publish_event("host.degraded", {"host": h.host, "reason": h.faults})
    elif before and not h.faults:
        recovery.publish_event("host.healthy", {"host": h.host})
    try:
        if h.faults and not h.closed and api.disabled_for(h.host) is None:   # one that an admin has disabled is theirs to enable
            api.close(h.host, CLOSED + h.faults)
            h.closed = True
        elif h.closed and not h.faults:
            if (api.disabled_for(h.host) or "").startswith(CLOSED):
                api.open(h.host)
            h.closed = False
        db.commit()
    except Exception as exc:  # best-effort: tried again in the next cycle
        db.rollback()
        log.warning("compute-api did not change %s: %s", h.host, exc)


def _watch(db, h, stale: bool, alone: bool, now: datetime) -> None:
    """A host that is up or suspect."""
    if alone:
        if h.state == "up":
            log.warning("%s is silent, and so is every other host: nothing is fenced", h.host)
        h.state, h.suspect_at = "suspect", now  # the time to report again starts when the first one is heard
        db.commit()
        return
    if h.state == "suspect" and not h.suspect_at:
        h.suspect_at = now
    new = next_state(h.state, stale, bool(h.suspect_at) and (now - h.suspect_at).total_seconds() >= CONFIRM)
    if new == "recovering":
        why = segments.too_many(db, h, now)
        if not why:
            recovery.report(db, h, "monitor", now, None)
        elif not h.held:
            h.held = True
            db.commit()
            log.warning("%s is silent and not recovered: %s", h.host, why)
            recovery.publish_event("host.recovery_held", {"host": h.host, "segment": db.get(Segment, h.segment_id).name, "reason": why})
        return
    if new == "suspect" and h.state == "up":
        h.suspect_at = now
    if new == "up":
        h.suspect_at, h.fails, h.held = None, 0, False
    h.state = new
    db.commit()
