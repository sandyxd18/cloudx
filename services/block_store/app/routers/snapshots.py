from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException
from shared import policy
from shared.auth_middleware import CurrentUser, InternalAuth, require_user_or_internal
from sqlalchemy import select

from ..db import DB
from ..lookups import can_access, require_snapshot, require_volume, snapshot_project
from ..models import GroupSnapshot, Snapshot, Volume
from ..schemas import ImageUploadIn, SnapshotIn
from ..serializers import snapshot_to_os_dict
from ..service import _do_create_snapshot, start_snapshot_delete

router = APIRouter()


# ── Snapshots ──────────────────────────────────────────────────────────────────

@router.post("/volumes/{ref}/snapshots", status_code=201)
def create_volume_snapshot(ref: str, payload: SnapshotIn, current: Annotated[dict, Depends(policy.require("block-store:snapshot:create", require_user_or_internal))], db: DB):
    return _do_create_snapshot(db, require_volume(db, ref, current).id, payload.name)


@router.post("/volumes/{ref}/upload-image", status_code=202)
def upload_volume_image(ref: str, payload: ImageUploadIn, current: Annotated[dict, Depends(policy.require("block-store:volume:upload-image", require_user_or_internal))], db: DB):
    """Snapshot the volume and upload the snapshot as an image (Cinder's os-volume_upload_image). The work is done by
    the block-store-worker that owns the volume; the image appears when it ends, and a failure leaves the snapshot in
    `error` with the reason. An encrypted volume becomes an encrypted image (its LUKS container, raw). Returns the snapshot."""
    volume = require_volume(db, ref, current)
    owner = payload.project_id if current.get("role") == "admin" else None  # only an admin or a service names the owner
    image = {"name": payload.image_name, "project_id": owner or volume.project_id,
             "visibility": payload.visibility, "disk_format": "qcow2"}
    if volume.encryption_key_id:   # the LUKS container as it is; the worker gives the image its own copy of the key
        image.update(disk_format="raw", encryption_key_id=volume.encryption_key_id)
    return _do_create_snapshot(db, volume.id, f"{payload.image_name}-root", upload_image=image)


@router.post("/snapshots", status_code=201)
def create_snapshot(payload: SnapshotIn, volume: str, current: Annotated[dict, Depends(policy.require("block-store:snapshot:create"))], db: DB):
    return _do_create_snapshot(db, require_volume(db, volume, current).id, payload.name)


@router.get("/snapshots")
def list_snapshots(current: CurrentUser, db: DB):
    owner = {v.id: v.project_id for v in db.scalars(select(Volume)).all()}
    admin = current.get("role") == "admin"
    return {"items": [snapshot_to_os_dict(s) for s in db.scalars(select(Snapshot).order_by(Snapshot.created_at)).all()
                      if (s.volume_id in owner or admin) and can_access(owner.get(s.volume_id), current)]}


@router.get("/internal/snapshots", dependencies=[InternalAuth])
def internal_snapshots(db: DB):
    """Every snapshot, for billing."""
    return {"items": [{"id": s.id, "name": s.name, "project_id": snapshot_project(db, s), "size_gb": s.size_gb, "status": s.status, "created_at": s.created_at}
                      for s in db.scalars(select(Snapshot))]}


@router.get("/snapshots/{ref}")
def show_snapshot(ref: str, current: CurrentUser, db: DB):
    return snapshot_to_os_dict(require_snapshot(db, ref, current))


@router.delete("/snapshots/{ref}")
def delete_snapshot(ref: str, current: Annotated[dict, Depends(policy.require("block-store:snapshot:delete"))], db: DB):
    snapshot = require_snapshot(db, ref, current)
    if snapshot.group_snapshot_id and (gs := db.get(GroupSnapshot, snapshot.group_snapshot_id)):
        raise HTTPException(status_code=409, detail=f"the snapshot is part of group snapshot '{gs.name}'; delete the group snapshot")
    volume = db.get(Volume, snapshot.volume_id)
    if volume and volume.status == "migrating":   # the end of the move renames what the snapshot depends on
        raise HTTPException(status_code=409, detail="the volume of the snapshot is migrating; delete the snapshot when that is done")
    start_snapshot_delete(db, snapshot)
    return {"status": "deleting", "id": snapshot.id, "name": snapshot.name}
