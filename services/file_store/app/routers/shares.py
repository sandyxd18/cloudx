"""Shares: made, resized, put back to a snapshot and deleted by the worker; these routes only ask for it."""
from fastapi import APIRouter, BackgroundTasks, HTTPException
from pydantic import BaseModel, Field, field_validator
from shared.fs_validate import check_size
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import access
from ..access import Caller, CallerOrService, check_quota, event, find, project_of, rows
from ..db import DB
from ..models import Share, ShareNetwork, Snapshot, new_id
from .share_networks import RenameIn

router = APIRouter()
MAX_EXPORT_ID = 65535  # 16 bits in ganesha
GB = 2 ** 30


class SizeIn(BaseModel):
    size_gb: int

    @field_validator("size_gb")
    @classmethod
    def _size(cls, v):
        return check_size(v)


class ShareIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    size_gb: int | None = None   # needed without a snapshot
    share_network_id: str
    snapshot_id: str | None = None

    @field_validator("size_gb")
    @classmethod
    def _size(cls, v):
        return v if v is None else check_size(v)


class RevertIn(BaseModel):
    snapshot_id: str


def out(db: Session, s: Share) -> dict:
    n = db.get(ShareNetwork, s.share_network_id)
    return {"id": s.id, "name": s.name, "project_id": s.project_id, "share_network_id": s.share_network_id,
            "size_gb": s.size_gb, "used_bytes": s.used_bytes, "status": s.status, "status_reason": s.status_reason, "protocol": n.protocol.upper(),
            "export_location": f"//{n.ip}/{s.id}" if n.protocol == "smb" else f"{n.ip}:/{s.id}",
            "export_location_ro": f"//{n.ip}/{s.id}-ro" if n.protocol == "smb" else None, "snapshot_id": s.snapshot_id, "created_at": s.created_at.isoformat()}


def next_export_id(db: Session, nid: str) -> int:
    """The next export number of a share network, taken in the caller's transaction."""
    n = db.execute(update(ShareNetwork).where(ShareNetwork.id == nid).values(last_export_id=ShareNetwork.last_export_id + 1)
                   .returning(ShareNetwork.last_export_id).execution_options(synchronize_session=False)).scalar_one()
    if n > MAX_EXPORT_ID:
        db.rollback()
        raise HTTPException(409, "This share network has no export numbers left: create the share on a new share network")
    return n


def _commit(db: Session, what: str) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, f"{what} name already exists") from None


def _available(s: Share) -> None:
    if s.status != "available":
        raise HTTPException(409, f"Share is {s.status}, not available")


def _change(db: Session, s: Share, current: dict, tasks: BackgroundTasks, change: str, **columns) -> dict:
    for column, value in columns.items():
        setattr(s, column, value)
    s.status_reason = None
    payload = event(s, current, change=change)
    db.commit()
    tasks.add_task(access.publish_event, "share.update", payload)
    return out(db, s)


@router.post("/shares", status_code=201)
def create_share(body: ShareIn, current: Caller("share:create"), db: DB, tasks: BackgroundTasks):
    project = project_of(current)
    n = find(db, ShareNetwork, body.share_network_id, current, write=True)
    if n.status != "active":
        raise HTTPException(409, f"Share network is {n.status}, not active")
    source, size = None, body.size_gb
    if body.snapshot_id:
        source = find(db, Snapshot, body.snapshot_id, current, write=True)
        if source.status != "available":
            raise HTTPException(409, f"Snapshot is {source.status}, not available")
        size = size or source.size_gb
        if size < source.size_gb:
            raise HTTPException(409, f"The snapshot is of {source.size_gb} GB: a share from it cannot be smaller")
        of = db.get(ShareNetwork, db.get(Share, source.share_id).share_network_id)
        if of.share_type != n.share_type:
            raise HTTPException(409, f"The snapshot is of the type {of.share_type}, and this share network has shares of the type {n.share_type}")
        if of.host != n.host and n.share_type != "ceph":
            raise HTTPException(409, "The snapshot is on another node than this share network: use a share network on the same node")
    if size is None:
        raise HTTPException(422, "size_gb is needed")
    check_quota(db, project, max_shares=1, max_share_gb=size)
    s = Share(name=body.name, project_id=project, share_network_id=n.id, size_gb=size, snapshot_id=source.id if source else None, export_id=next_export_id(db, n.id))
    db.add(s)
    _commit(db, "Share")
    tasks.add_task(access.publish_event, "share.create", event(s, current))
    return out(db, s)


@router.get("/shares")
def list_shares(current: Caller("share:list"), db: DB):
    return {"items": [out(db, s) for s in rows(db, Share, current)]}


@router.get("/shares/{ref}")
def get_share(ref: str, current: CallerOrService("share:show"), db: DB):
    return out(db, find(db, Share, ref, current))


@router.patch("/shares/{ref}")
def rename_share(ref: str, body: RenameIn, current: Caller("share:update"), db: DB):
    s = find(db, Share, ref, current, write=True)
    s.name = body.name
    _commit(db, "Share")
    return out(db, s)


@router.post("/shares/{ref}/extend")
def extend_share(ref: str, body: SizeIn, current: Caller("share:extend"), db: DB, tasks: BackgroundTasks):
    s = find(db, Share, ref, current, write=True)
    _available(s)
    if body.size_gb <= s.size_gb:
        raise HTTPException(409, "New size must be larger than the current size")
    check_quota(db, s.project_id, max_share_gb=body.size_gb - s.size_gb)
    return _change(db, s, current, tasks, "extend", size_gb=body.size_gb, status="extending")


@router.post("/shares/{ref}/shrink")
def shrink_share(ref: str, body: SizeIn, current: Caller("share:shrink"), db: DB, tasks: BackgroundTasks):
    """The share is away while its file system is made smaller; the worker refuses when the files do not fit."""
    s = find(db, Share, ref, current, write=True)
    _available(s)
    if body.size_gb >= s.size_gb:
        raise HTTPException(409, "New size must be smaller than the current size")
    if (s.used_bytes or 0) >= body.size_gb * GB:
        raise HTTPException(409, f"The share holds {s.used_bytes / GB:.1f} GB: that does not fit in {body.size_gb} GB")
    return _change(db, s, current, tasks, "shrink", size_gb=body.size_gb, status="shrinking")


@router.post("/shares/{ref}/revert")
def revert_share(ref: str, body: RevertIn, current: Caller("share:revert"), db: DB, tasks: BackgroundTasks):
    """Everything written since the snapshot is lost. The share gets the size that the snapshot has."""
    s = find(db, Share, ref, current, write=True)
    _available(s)
    snap = find(db, Snapshot, body.snapshot_id, current, write=True)
    if snap.share_id != s.id:
        raise HTTPException(409, "The snapshot is of another share")
    if snap.status != "available":
        raise HTTPException(409, f"Snapshot is {snap.status}, not available")
    if snap.size_gb > s.size_gb:
        check_quota(db, s.project_id, max_share_gb=snap.size_gb - s.size_gb)
    return _change(db, s, current, tasks, "revert", size_gb=snap.size_gb, status="reverting", revert_to=snap.id, task=new_id()[:8])


@router.delete("/shares/{ref}", status_code=202)
def delete_share(ref: str, current: Caller("share:delete"), db: DB):
    s = find(db, Share, ref, current, write=True)
    if s.status == "deleting":
        raise HTTPException(409, "Share is already being deleted")
    if n := db.scalar(select(func.count()).select_from(Snapshot).where(Snapshot.share_id == s.id)):
        raise HTTPException(409, f"Share still has {n} snapshot{'s' if n > 1 else ''}")
    s.status, s.status_reason = "deleting", None
    db.commit()
    return out(db, s)
