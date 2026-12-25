"""Move the protected servers of a host that is down, up to AT_ONCE at a time, and try again what did not work.

Everything is in the database, and step() is called again and again until nothing is left to do. So nothing is lost when
ha-api stops, and the other hosts are watched meanwhile. The order for each server is fixed: the host is forced down, the disks
of the server are cut off from it, and only then the server is evacuated."""
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from shared.ha_logic import SHARED, SHARED_NFS, is_stale, partition
from sqlalchemy import select

from . import segments
from .models import Host, Notification, Protected, Recovery, Segment, alive_at

log = logging.getLogger("ha-api")
AT_ONCE = 5
FIRST, LONGEST, WINDOW = 10, 300, 1800   # seconds: before the second attempt, between two of them at most, and for all of them
VERIFY = 300   # seconds an evacuated server gets to come up
OPEN = ("pending", "running")
_rpc = None


def publish_event(event_type: str, payload: dict) -> None:
    """Never raises: a broker that is away does not stop a recovery."""
    global _rpc
    try:
        if _rpc is None:
            from shared.rpc import RPCClient
            _rpc = RPCClient()
        _rpc.publish_event(event_type, payload)
    except Exception as exc:
        log.warning("event %s not sent: %s", event_type, exc)


def report(db, h: Host, source: str, now: datetime, payload: str | None) -> Notification:
    """Somebody says that the host is down. Its recovery starts, unless there is one or the host is known to be down."""
    why = "the host is in maintenance" if h.maintenance else {"recovering": "its recovery is under way", "fenced": "the host is fenced already", "down": "the host is known to be down"}.get(h.state)
    n = Notification(host=h.host, source=source[:200], payload=(payload or "")[:2000] or None, status="ignored" if why else "running", message=why,
                     created_at=now, finished_at=now if why else None)
    db.add(n)
    if not why:
        h.state, h.suspect_at, h.held = "recovering", None, False
    db.commit()
    if not why:
        log.warning("%s is down (%s says): recovering its servers", h.host, source)
        publish_event("host.down", {"host": h.host, "source": n.source})
    return n


def again(db, r: Recovery, now: datetime) -> None:
    """Try a server once more that had failed."""
    n, h = db.get(Notification, r.notification_id), db.get(Host, r.host)
    r.status, r.attempts, r.refused, r.since, r.next_at, r.finished_at = "pending", 0, 0, None, None, None
    n.status, n.finished_at, h.state = "running", None, "recovering"
    db.commit()


def _end(r: Recovery, status: str, message: str | None, now: datetime) -> None:
    r.status, r.message, r.finished_at = status, (message or "")[:500] or None, now
    about = {"server_id": r.server_id, "project_id": r.project_id, "old_host": r.host}
    if status == "done":
        publish_event("server.recover", about)
    elif status == "failed":
        publish_event("server.recover_error", {**about, "reason": r.message})


def protected(db, h: Host | None, servers) -> dict[str, str]:
    """The protected servers with their projects: each that a user named, and every one of a segment that protects all."""
    prot = {p.server_id: p.project_id for p in db.scalars(select(Protected))}
    s = db.get(Segment, h.segment_id) if h and h.segment_id else None
    if s and s.protect_all:
        prot = {x["id"]: x.get("project_id") for x in servers if x["host"] == h.host} | prot
    return prot


def _prepare(db, api, h: Host, n: Notification, servers: dict, now: datetime) -> None:
    api.force_down(h.host)
    prot = protected(db, h, servers.values())
    mine = [s for s in servers.values() if s["host"] == h.host and s["id"] in prot]
    where = {sid: [w for _, w in vols] for sid, vols in api.volumes().items()} if mine else {}
    ok, skipped = partition(mine, set(prot), h.host, where)
    if not h.initiator_iqn:  # only an iSCSI volume needs the node's initiator name; a Ceph or NFS one is fenced without it
        needs = [sid for sid in ok if any(x not in SHARED for x in where[sid])]
        skipped += [(sid, "host never reported an initiator iqn; cannot fence") for sid in needs]
        ok = [sid for sid in ok if sid not in needs]
    for sid in ok:
        db.add(Recovery(notification_id=n.id, host=h.host, server_id=sid, project_id=prot[sid], status="pending",
                        want="SHUTOFF" if servers[sid]["status"] == "SHUTOFF" else "ACTIVE", started_at=now))
    for sid, why in skipped:
        db.add(Recovery(notification_id=n.id, host=h.host, server_id=sid, project_id=prot[sid], status="skipped", message=why, started_at=now, finished_at=now))
    n.prepared = True
    db.commit()


def _move(api, sid: str, cut: str | None, note: str | None, volumes: list, iqn: str, address: str | None, hosts: list | None) -> dict:
    """In a thread of its own, so without the database: cut the disks off and evacuate."""
    out = {"cut": cut, "note": note, "nfs": False, "error": None, "refused": False}
    if cut != "all":
        try:
            left = api.fence(iqn, [v for v, _ in volumes], address)
        except Exception as exc:
            return {**out, "cut": "part" if getattr(exc, "cut", False) else cut, "error": f"its disks could not be cut off from the host: {exc}"}
        idle = [v for v, _ in volumes if left.get(v) == "no-watcher"]
        locked = [v for v, _ in volumes if left.get(v) == "no-fence"]
        out["cut"], out["nfs"] = "all", any(w == SHARED_NFS and left.get(v) != "no-fence" for v, w in volumes)
        out["note"] = "; ".join(filter(None, [
            note,
            f"no Ceph client found on {', '.join(idle)}; " + ("an earlier attempt may have cut it off" if cut else "only the watchdog stops an old guest") if idle else "",
            f"no NFS fence for {', '.join(locked)}; only the image lock and the watchdog stop an old guest" if locked else ""])) or None
    try:
        api.evacuate(sid, hosts)
    except Exception as exc:
        out["error"], out["refused"] = str(exc), True
    return out


def _failed(r: Recovery, why: str, now: datetime) -> None:
    r.attempts += 1
    wait = min(FIRST * 2 ** (r.attempts - 1), LONGEST)
    if now + timedelta(seconds=wait) > r.since + timedelta(seconds=WINDOW):
        _end(r, "failed", f"{why} (after {r.attempts} attempts)", now)
    else:
        r.message, r.next_at = f"{why}; tried again"[:500], now + timedelta(seconds=wait)


def step(db, api, h: Host, now: datetime, leading=lambda: True) -> None:
    """What can be done now for a host that is `recovering`."""
    n = db.scalars(select(Notification).where(Notification.host == h.host, Notification.status == "running").order_by(Notification.created_at.desc())).first()
    if n is None:   # from before there were notifications
        n = Notification(host=h.host, source="monitor", status="running", created_at=now)
        db.add(n)
        db.commit()
    try:
        servers = {s["id"]: s for s in api.servers() if s["status"] != "DELETED"}
        if not n.prepared:
            _prepare(db, api, h, n, servers, now)
        rows = db.scalars(select(Recovery).where(Recovery.notification_id == n.id).order_by(Recovery.started_at, Recovery.server_id)).all()
        heard = heard_since(h, n, now)
        _start(db, api, h, n, rows, servers, heard, now, leading)
        _verify(api, rows, servers, now)
        n.message = None
    except Exception as exc:   # compute-api or block-store does not answer: the next step tries again
        log.warning("the recovery of %s waits: %s", h.host, exc)
        db.rollback()
        n.message = f"waiting: {exc}"[:500]
        db.commit()
        return
    db.commit()
    if not any(r.status in OPEN for r in rows):
        _finish(db, api, h, n, rows, heard, now)


def _start(db, api, h, n, rows, servers, heard, now, leading) -> None:
    room, batch = AT_ONCE - sum(r.status == "running" for r in rows), []
    for r in rows:
        if r.status != "pending":
            continue
        s = servers.get(r.server_id)
        if s is None:
            _end(r, "skipped", "the server is deleted", now)
        elif s["host"] != h.host:   # an ha-api that stopped had moved it, or an admin has
            r.status, r.moved_at = "running", now
        elif heard and not r.cut:
            _end(r, "skipped", "the host is heard again; the server stays on it", now)
        elif len(batch) < room and (r.next_at is None or r.next_at <= now):
            batch.append(r)
    if not batch or not leading():
        return
    if not (h.watchdog_at and (now - h.watchdog_at).total_seconds() <= 120 + (now - batch[0].started_at).total_seconds()):
        for r in batch:
            r.note = r.note or "no watchdog seen; old VMs may still run"
    volumes = api.volumes()
    for r in batch:
        r.since = r.since or now
    hosts = segments.targets(db, api, h, n, batch, now, publish_event)
    for r in [r for r in batch if hosts[r.server_id] == []]:
        r.refused += 1
        _failed(r, f"no other host of the segment {db.get(Segment, h.segment_id).name} can take it", now)
        batch.remove(r)
    todo = [(r.server_id, r.cut, r.note, volumes.get(r.server_id, []), h.initiator_iqn or "", h.address, hosts[r.server_id]) for r in batch]
    for r in batch:
        r.cut = r.cut or "part"   # if ha-api stops now, nobody knows how far it came
    db.commit()
    if not batch:
        return
    with ThreadPoolExecutor(AT_ONCE) as pool:
        results = list(pool.map(lambda args: _move(api, *args), todo))
    for r, out in zip(batch, results):
        r.cut, r.note = out["cut"], out["note"]
        h.nfs_blocked = h.nfs_blocked or bool(h.address and out["nfs"])
        if out["error"]:
            h.fails += r.cut != "all"
            r.refused += out["refused"]
            _failed(r, out["error"], now)
        else:
            r.status, r.moved_at, r.message = "running", now, None
    if any(r.cut != "all" for r in batch) and not any(r.cut for r in rows) and h.address:
        try:   # the block at the NFS server may be in place; a node that answers again would otherwise stay cut off from it
            api.unfence(h.address)
        except Exception:  # best-effort: the failure that matters is the one recorded above
            pass


def _verify(api, rows, servers, now) -> None:
    for r in rows:
        if r.status != "running":
            continue
        if r.server_id not in servers:
            _end(r, "skipped", "the server is deleted", now)
            continue
        status = api.server_status(r.server_id)
        if status == r.want:
            _end(r, "done", r.note, now)
        elif status == "ERROR":
            _end(r, "failed", f"the server went into ERROR on its new host, not {r.want}", now)
        elif (now - r.moved_at).total_seconds() > VERIFY:
            _end(r, "failed", f"not {r.want} within {VERIFY} seconds", now)


def _finish(db, api, h, n, rows, heard, now) -> None:
    count = {s: sum(r.status == s for r in rows) for s in ("done", "failed", "skipped")}
    n.status, n.finished_at = "failed" if count["failed"] else "finished", now
    n.message = f"{count['done']} moved, {count['failed']} failed, {count['skipped']} skipped"
    h.state = "fenced" if any(r.cut for r in rows) else "down"
    db.commit()
    publish_event("host.recovered", {"host": h.host, **count})
    if h.state == "down" and heard:
        back(db, api, h)


def heard_since(h: Host, n: Notification, now: datetime) -> bool:
    return alive_at(h) > n.created_at and not is_stale(alive_at(h), now)


def look_again(db, api, h: Host, now: datetime) -> None:
    """A host that is `down` is in service again once it is heard after the last report."""
    last = db.scalars(select(Notification).where(Notification.host == h.host, Notification.status != "ignored").order_by(Notification.created_at.desc())).first()
    if last and heard_since(h, last, now):
        back(db, api, h)


def back(db, api, h: Host) -> None:
    """A host that is heard again and has every disk it had: it can be used as before."""
    try:
        api.force_up(h.host)
    except Exception as exc:   # tried again with the next heartbeat that is seen
        log.warning("%s is heard again, but compute-api does not take it back: %s", h.host, exc)
        return
    h.state, h.fails, h.suspect_at = "up", 0, None
    db.commit()


def forget_deleted(db, api) -> None:
    """A server that was deleted is no longer protected."""
    prot = db.scalars(select(Protected)).all()
    there = {s["id"] for s in api.servers()} if prot else set()
    for p in prot:
        if p.server_id not in there and api.is_gone(p.server_id):
            db.delete(p)
    db.commit()
