"""Snapshots: the files of a share at one moment."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from ..access import Caller, check_quota, find, rows
from ..db import DB
from ..models import Share, Snapshot
from .share_networks import RenameIn
from .shares import _available, _commit

router = APIRouter()


class SnapshotIn(BaseModel):
    share_id: str
    name: str = Field(min_length=1, max_length=255)


def out(s: Snapshot) -> dict:
    return {"id": s.id, "name": s.name, "project_id": s.project_id, "share_id": s.share_id, "size_gb": s.size_gb,
            "status": s.status, "status_reason": s.status_reason, "created_at": s.created_at.isoformat()}


@router.post("/snapshots", status_code=201)
def create_snapshot(body: SnapshotIn, current: Caller("snapshot:create"), db: DB):
    share = find(db, Share, body.share_id, current, write=True)
    _available(share)
    check_quota(db, share.project_id, max_share_snapshots=1, max_share_gb=share.size_gb)
    s = Snapshot(name=body.name, project_id=share.project_id, share_id=share.id, size_gb=share.size_gb)
    db.add(s)
    _commit(db, "Snapshot")
    return out(s)


@router.get("/snapshots")
def list_snapshots(current: Caller("snapshot:list"), db: DB, share_id: str | None = None):
    share = find(db, Share, share_id, current).id if share_id else None
    return {"items": [out(s) for s in rows(db, Snapshot, current) if share in (None, s.share_id)]}


@router.get("/snapshots/{ref}")
def get_snapshot(ref: str, current: Caller("snapshot:show"), db: DB):
    return out(find(db, Snapshot, ref, current))


@router.patch("/snapshots/{ref}")
def rename_snapshot(ref: str, body: RenameIn, current: Caller("snapshot:update"), db: DB):
    s = find(db, Snapshot, ref, current, write=True)
    s.name = body.name
    _commit(db, "Snapshot")
    return out(s)


@router.delete("/snapshots/{ref}", status_code=202)
def delete_snapshot(ref: str, current: Caller("snapshot:delete"), db: DB):
    s = find(db, Snapshot, ref, current, write=True)
    if db.scalar(select(func.count()).select_from(Share).where(
            ((Share.snapshot_id == s.id) & Share.ready_at.is_(None) & (Share.status != "deleting")) | ((Share.revert_to == s.id) & (Share.status == "reverting")))):
        raise HTTPException(409, "Snapshot is in use: a share is being made from it, or put back to it")
    s.status, s.status_reason = "deleting", None
    db.commit()
    return out(s)
