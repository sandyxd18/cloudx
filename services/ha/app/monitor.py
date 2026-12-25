"""Instance HA monitor: decide with shared.ha_logic, act through the compute and block-store APIs."""
from __future__ import annotations

import logging
import os
import time
from datetime import datetime

import requests
from sqlalchemy import select

from shared import catalog
from shared.ha_logic import SHARED, SHARED_CEPH, SHARED_NFS, is_stale, next_state, partition

log = logging.getLogger("ha-api")
SERVICES = {"compute": "compute", "block": "volume"}
POLL = 10     # seconds between cycles
REFENCE = 30  # seconds between two times the block of a host fenced at the NFS server is put back
CONFIRM = 30  # a suspect host must still be silent this long after it was first flagged
VERIFY = 300  # seconds an evacuated server gets to turn ACTIVE
WAIT = 5
FENCE_WAIT = 30  # block-store gives its worker this long for one volume


class Failure(RuntimeError):
    pass


class Api:
    """Internal-token client. Tests replace this with a fake."""

    def call(self, svc, method, path, body=None, timeout=10):
        h = {"X-Internal-Token": os.getenv("INTERNAL_TOKEN", "")}
        r = requests.request(method, catalog.url(SERVICES[svc]) + path, headers=h, json=body, timeout=timeout)
        if r.status_code >= 400:
            raise Failure(f"{method} {svc}{path} -> {r.status_code} {r.text[:150]}")
        return r.json() if r.content else {}

    def servers(self) -> list[dict]:
        return self.call("compute", "GET", "/internal/servers")["servers"]

    def server(self, sid: str) -> dict:
        return self.call("compute", "GET", f"/servers/{sid}")

    def server_volume_hosts(self, sid: str) -> list[str | None]:
        """Host of every volume attached to the server (root included); [] means unknown. A Ceph or NFS volume has no
        host: it is reported as SHARED_CEPH or SHARED_NFS, an LVM volume without a host as None."""
        items = self.call("block", "GET", "/volumes")["items"]
        shared = {"ceph": SHARED_CEPH, "nfs": SHARED_NFS}
        return [v.get("host") or shared.get((v.get("backend") or "").lower())
                for v in items if v.get("attached_to_server_id") == sid]

    def force_down(self, host: str) -> None:
        self.call("compute", "PUT", f"/os-services/{host}", {"forced_down": True})

    def fence(self, iqn: str, volume_ids: list[str], address: str | None = None) -> dict[str, str]:
        """Cut the dead node off the volumes. Raises when any of them could not be fenced; returns {volume id: result}
        for the volumes where nothing was cut: `no-watcher` (a Ceph image no client had open: a powered-off node, or a
        watch that has expired), `no-client` (an NFS volume: the node is blocked at the NFS server but had no client
        there) and `no-fence` (an NFS volume with no NFS fence worker or no node address: only the image lock and the
        watchdog guard it). `address` is the node's IP, which the NFS fence needs."""
        body = {"initiator_iqn": iqn, "volume_ids": volume_ids} | ({"node_address": address} if address else {})
        res = self.call("block", "POST", "/internal/fence", body, timeout=FENCE_WAIT * len(volume_ids) + 10)["results"]
        bad = {k: v for k, v in res.items() if v not in ("ok", "no-watcher", "no-client", "no-fence")}
        if bad:
            raise Failure(f"fence failed: {bad}")
        return {k: v for k, v in res.items() if v != "ok"}

    def unfence(self, address: str) -> str:
        """Let a node that was blocked at the NFS server reach it again. Raises Failure when that did not work."""
        return self.call("block", "POST", "/internal/unfence", {"address": address}).get("result", "ok")

    def refence(self, address: str) -> str:
        """Put the block of a node that stays fenced at the NFS server back (the server may have lost it by rebooting).
        Raises Failure when that did not work."""
        return self.call("block", "POST", "/internal/refence", {"address": address}).get("result", "ok")

    def evacuate(self, sid: str) -> None:
        self.call("compute", "POST", f"/servers/{sid}/evacuate", timeout=60)  # it picks a host and reads every port first

    def server_status(self, sid: str) -> str:
        return self.server(sid).get("status", "")

    def server_volume_ids(self, sid: str) -> list[str]:
        items = self.call("block", "GET", "/volumes")["items"]
        return [v["id"] for v in items if v.get("attached_to_server_id") == sid]


def _rec(db, host, sid, project, status, msg=None):
    from .main import Recovery
    r = Recovery(host=host, server_id=sid, project_id=project, status=status, message=msg,
                 finished_at=datetime.utcnow() if status in ("done", "failed", "skipped") else None)
    db.add(r)
    db.commit()
    return r


def _wait_for(api, sid, *want: str) -> bool:
    """True once the server has the status `want`: the one compute gives it back after the rebuild, which is the status
    it had before (ACTIVE or SHUTOFF; a server that was in ERROR comes back ACTIVE)."""
    end = time.monotonic() + VERIFY
    while True:
        if api.server_status(sid) in want:
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(WAIT)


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


def settle(db, api, h) -> None:
    """Close what a recovery of this host left open when its ha-api stopped. A server that is still on the host is moved
    by the recovery that follows, which has a record of its own."""
    from .main import Recovery
    left = db.scalars(select(Recovery).where(Recovery.host == h.host, Recovery.status == "running")).all()
    where = {s["id"]: s["host"] for s in api.servers()} if left else {}
    for r in left:
        if r.server_id not in where:
            r.status, r.message = "skipped", "the server is deleted"
        elif where[r.server_id] == h.host:
            r.status, r.message = "failed", "ha-api stopped before the server was moved; it is tried again"
        elif _wait_for(api, r.server_id, "ACTIVE", "SHUTOFF"):
            r.status = "done"
        else:
            r.status, r.message = "failed", f"not ACTIVE within {VERIFY}s"
        r.finished_at = datetime.utcnow()
        db.commit()


def recover(db, api, h, leading=lambda: True) -> None:
    """Order is fixed: forced_down, fence (iSCSI ACL, Ceph blocklist), evacuate. A fence failure means no evacuate at all.
    Everything in it can be done twice: when ha-api stops halfway, the instance that leads next starts it again."""
    from .main import Protected
    settle(db, api, h)
    prot = {p.server_id: p.project_id for p in db.scalars(select(Protected))}
    mine = [s for s in api.servers() if s["host"] == h.host and s["id"] in prot and s["status"] != "DELETED"]
    vol_hosts = {s["id"]: api.server_volume_hosts(s["id"]) for s in mine}
    ok, skipped = partition(mine, set(prot), h.host, vol_hosts)
    if not h.initiator_iqn:  # only an iSCSI volume needs the node's initiator name; a Ceph or NFS one is fenced without it
        needs = [sid for sid in ok if any(x not in SHARED for x in vol_hosts[sid])]
        skipped += [(sid, "host never reported an initiator iqn; cannot fence") for sid in needs]
        ok = [sid for sid in ok if sid not in needs]
    want = {s["id"]: "SHUTOFF" if s["status"] == "SHUTOFF" else "ACTIVE" for s in mine}
    volumes = {sid: api.server_volume_ids(sid) for sid in ok}
    unfenced: dict[str, str] = {}
    try:
        api.force_down(h.host)
        for sid in ok:  # a request for each server: one for all of them takes longer than ha-api and the proxies wait
            unfenced |= api.fence(h.initiator_iqn or "", volumes[sid], h.address)
    except Exception as exc:  # best-effort: any failure here must leave the host suspect and block evacuate
        if h.address:  # the NFS block may be in place; a node that answers again would otherwise stay cut off from it
            try:
                api.unfence(h.address)
            except Exception:  # best-effort: the failure that matters is the one recorded below
                pass
        h.fails += 1
        h.nfs_blocked = False
        _rec(db, h.host, None, None, "failed", f"fencing attempt {h.fails} failed: {exc}")
        h.state = "suspect"
        db.commit()
        return
    nfs = [v for sid in ok for v, where in zip(volumes[sid], vol_hosts[sid]) if where == SHARED_NFS]
    h.nfs_blocked = bool(h.address) and any(unfenced.get(v) != "no-fence" for v in nfs)  # blocked there, so keep it so
    for sid, why in skipped:
        _rec(db, h.host, sid, prot[sid], "skipped", why)
    nowd = "" if h.watchdog_at and (datetime.utcnow() - h.watchdog_at).total_seconds() <= 120 else \
        "no watchdog seen; old VMs may still run"
    for sid in ok:
        if not leading():
            log.warning("another ha-api leads now and goes on with the recovery of %s", h.host)
            return
        idle = [v for v in volumes[sid] if unfenced.get(v) == "no-watcher"]
        locked = [v for v in volumes[sid] if unfenced.get(v) == "no-fence"]
        note = "; ".join(filter(None, [
            nowd,
            f"no Ceph client found on {', '.join(idle)}; only the watchdog stops an old guest" if idle else "",
            f"no NFS fence for {', '.join(locked)}; only the image lock and the watchdog stop an old guest" if locked else ""]))
        r = _rec(db, h.host, sid, prot[sid], "running", note or None)
        try:
            api.evacuate(sid)
            good = _wait_for(api, sid, want[sid])
            r.status, r.message = ("done", note or None) if good else ("failed", f"not {want[sid]} within {VERIFY}s")
        except Exception as exc:  # best-effort: record and carry on with the next server
            r.status, r.message = "failed", str(exc)[:200]
        r.finished_at = datetime.utcnow()
        db.commit()
    h.state = "fenced"
    db.commit()


def cycle(db, api, now: datetime, leading=lambda: True) -> None:
    """`leading` says whether this instance still runs the monitor; a recovery can take longer than that lasts."""
    from .main import Host
    hosts = db.scalars(select(Host)).all()
    # Hosts that are all silent at once did not all die: it is ha-api that nobody reaches. Their servers still run, and
    # cutting them off from their disks would stop the whole cloud.
    alone = all(is_stale(h.last_seen, now) for h in hosts)
    for h in hosts:
        if h.state == "fenced" and h.nfs_blocked and h.address:
            keep_blocked(api, h, now)
        if h.state == "recovering":  # nobody works on it, or this would not run: the ha-api that did has stopped
            log.warning("going on with the recovery of %s", h.host)
            recover(db, api, h, leading)
            continue
        if h.state == "fenced":
            continue
        if alone:
            if h.state == "up":
                log.warning("%s is silent, and so is every other host: nothing is fenced", h.host)
            h.state, h.suspect_at = "suspect", now  # the time to report again starts when the first one is heard
            db.commit()
            continue
        stale = is_stale(h.last_seen, now)
        if h.state == "suspect" and not h.suspect_at:
            h.suspect_at = now
        confirmed = bool(h.suspect_at) and (now - h.suspect_at).total_seconds() >= CONFIRM
        new = next_state(h.state, stale, confirmed, h.fails)
        if new == "suspect" and h.state == "up":
            h.suspect_at = now
        if new == "up":
            h.suspect_at, h.fails = None, 0  # the next outage gets all its attempts
        h.state = new
        db.commit()
        if new == "recovering":
            recover(db, api, h, leading)