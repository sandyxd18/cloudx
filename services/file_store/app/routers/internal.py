"""For the other services: the work of a node and how it went (file-store-worker), what to bill, and what the reaper may delete."""
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, BackgroundTasks
from pydantic import BaseModel
from shared.auth_middleware import InternalAuth
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import access, nodes, peers
from ..access import event, log
from ..db import DB
from ..models import AccessRule, Share, ShareNetwork, Snapshot
from .shares import next_export_id

router = APIRouter()


@router.get("/internal/shares", dependencies=[InternalAuth])
def internal_shares(db: DB):
    """Every share, for billing."""
    return {"items": [{"id": s.id, "name": s.name, "project_id": s.project_id, "size_gb": s.size_gb, "status": s.status, "created_at": s.created_at}
                      for s in db.scalars(select(Share))]}


@router.get("/internal/fs-agent/{host}", dependencies=[InternalAuth])
def agent_state(host: str, db: DB, tasks: BackgroundTasks):
    nodes.heard(db, host)
    nets = list(db.scalars(select(ShareNetwork).where(ShareNetwork.host == host)))
    shares = list(db.scalars(select(Share).where(Share.share_network_id.in_([n.id for n in nets])))) if nets else []
    ids = [s.id for s in shares]
    if unnumbered := [s for s in shares if s.export_id is None]:  # made by an api of before, during an upgrade
        for s in unnumbered:
            s.export_id = next_export_id(db, s.share_network_id)
        db.commit()
    rules: dict[str, list] = {}
    for r in db.scalars(select(AccessRule).where(AccessRule.share_id.in_(ids))) if ids else []:
        rules.setdefault(r.share_id, []).append({"to": r.to_cidr, "level": r.level})
    for n in nets:
        if n.status != "deleting" and not peers.in_step(db, n):
            tasks.add_task(peers.sync_port, n.id)   # after the answer: the worker does not wait for networking-api
    sources = {x.id: x.share_id for x in db.scalars(select(Snapshot).where(Snapshot.id.in_([s.snapshot_id for s in shares if s.snapshot_id])))} if shares else {}
    return {
        "share_networks": [{"id": n.id, "share_type": n.share_type, "protocol": n.protocol, **({"smb_hash": n.smb_hash} if n.protocol == "smb" else {}), "leave": n.move_to is not None, "port_name": n.port_name, "mac": n.mac, "ip": n.ip, "prefix": n.prefix,
                            "gateway": n.gateway, "status": n.status, "status_reason": n.status_reason} for n in nets],
        "shares": [{"id": s.id, "share_network_id": s.share_network_id, "size_gb": s.size_gb, "status": s.status, "status_reason": s.status_reason,
                    "ready": s.ready_at is not None, "snapshot_id": s.snapshot_id, "snapshot_of": sources.get(s.snapshot_id), "revert_to": s.revert_to, "task": s.task,
                    "export_id": s.export_id, "rules": rules.get(s.id, [])} for s in shares],
        "snapshots": [{"id": s.id, "share_id": s.share_id, "size_gb": s.size_gb, "status": s.status}
                      for s in (db.scalars(select(Snapshot).where(Snapshot.share_id.in_(ids))) if ids else [])],
    }


class AliveIn(BaseModel):
    chassis: str | None = None
    room: dict[Literal["lvm", "ceph"], int]   # GB, for each type that the node can hold now
    protocols: list[Literal["nfs", "smb"]] = ["nfs"]


@router.post("/internal/fs-agent/{host}/alive", dependencies=[InternalAuth])
def agent_alive(host: str, body: AliveIn, db: DB):
    nodes.heard(db, host, body.chassis, body.room, body.protocols)
    return {"ok": True}


class Outcome(BaseModel):
    was: str | None = None      # the status the worker read: a request that came after it is not overwritten
    status: str | None = None   # None: only the other fields
    status_reason: str | None = None
    size_gb: int | None = None
    used_bytes: int | None = None


class ReportIn(BaseModel):
    share_networks: dict[str, Outcome | str] = {}   # just a status: a worker of 1.0, while the cloud is upgraded
    shares: dict[str, Outcome | str] = {}
    snapshots: dict[str, Outcome] = {}


KNOWN_TO_1_0 = ("creating", "active", "extending", "available", "error")


def _outcome(row, given: Outcome | str) -> Outcome | None:
    """What was said about a row, None when it is about a status that it has no more."""
    if isinstance(given, str):
        ok = row.status == "deleting" if given == "deleted" else row.status in KNOWN_TO_1_0
        return Outcome(status=given) if ok else None
    if given.status and (row.status != given.was or (given.status == "deleted") > (row.status == "deleting")):
        return None
    return given


def _settle(row, o: Outcome) -> None:
    row.status, row.status_reason = o.status, (o.status_reason or "")[:500] or None
    if o.status in ("available", "active") and hasattr(row, "ready_at") and not row.ready_at:
        row.ready_at = datetime.utcnow()


@router.post("/internal/fs-agent/{host}/report", dependencies=[InternalAuth])
def agent_report(host: str, body: ReportIn, db: DB, tasks: BackgroundTasks):
    """A node is only heard about what is its own: after a move, the old one may still speak."""
    mine = set(db.scalars(select(ShareNetwork.id).where(ShareNetwork.host == host).with_for_update()))
    for sid, given in body.snapshots.items():
        if (snap := db.get(Snapshot, sid, with_for_update=True)) and db.get(Share, snap.share_id).share_network_id in mine and (o := _outcome(snap, given)) and o.status:
            db.delete(snap) if o.status == "deleted" else _settle(snap, o)
    db.flush()
    for sid, given in body.shares.items():
        if (s := db.get(Share, sid, with_for_update=True)) and s.share_network_id in mine and (o := _outcome(s, given)):
            _share(db, s, o, tasks)
    db.commit()
    for nid, given in body.share_networks.items():
        if (n := db.get(ShareNetwork, nid, with_for_update=True, populate_existing=True)) and n.host == host and (o := _outcome(n, given)) and o.status:
            nodes.left(db, n) if o.status == "left" else _network(db, n, o)
        db.commit()
    return {"ok": True}


def _share(db: Session, s: Share, o: Outcome, tasks: BackgroundTasks) -> None:
    if o.used_bytes is not None:
        s.used_bytes = o.used_bytes
    if not o.status:
        return
    if o.status == "deleted":
        tasks.add_task(access.publish_event, "share.delete", event(s))
        db.query(AccessRule).filter_by(share_id=s.id).delete()
        db.delete(s)
        return
    if o.size_gb:   # the last change was not made: it is as it was
        s.size_gb, s.task = o.size_gb, None
    if o.status == "error" != s.status:
        tasks.add_task(access.publish_event, "share.error", event(s, reason=o.status_reason))
    _settle(s, o)


def _network(db: Session, n: ShareNetwork, o: Outcome) -> None:
    if o.status != "deleted":
        return _settle(n, o)
    try:
        peers.release(n.port_id)
        db.delete(n)
    except peers.AWAY as exc:   # the worker says it again every round
        n.status_reason = f"its port is not released: {peers.reason(exc)}"
        log.warning("share network %s: %s", n.id, n.status_reason)


@router.get("/internal/stale-errors", dependencies=[InternalAuth])
def stale_errors(hours: float, db: DB):
    """Shares, then share networks, that failed before ever becoming ready and are older than `hours` (the reaper deletes these, in this order)."""
    cut = datetime.utcnow() - timedelta(hours=hours)
    items = [{"id": r.id, "kind": k}
             for k, M in (("share", Share), ("share-network", ShareNetwork))
             for r in db.scalars(select(M).where(M.status == "error", M.ready_at.is_(None), M.created_at < cut))]
    return {"items": items}
