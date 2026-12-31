from typing import Annotated
from fastapi import APIRouter, Depends, HTTPException
from shared import policy
from shared.auth_middleware import CurrentUser, InternalAuth, UserOrInternal
from sqlalchemy import select

from .. import clients, keys
from ..db import DB
from ..lookups import can_access, name_taken, require_volume
from ..models import Volume, VolumeBackup, new_id
from ..schemas import BackupIn, RestoreIn
from ..serializers import obj_to_dict
from ..service import check_volume_quota, pick_lvm_host, refuse_while_moving, snapshot_server

router = APIRouter()


@router.post("/volumes/{ref}/backup", status_code=202)
def backup_volume(ref: str, payload: BackupIn, current: Annotated[dict, Depends(policy.require("block-store:backup:create"))], db: DB):
    """Create a full-data backup of a volume to object storage (MinIO/S3).

    Unlike a snapshot (which stays on the same backend), a backup exports the
    entire volume image and uploads it to the backup bucket, so it survives
    loss of the storage node — mirroring Swift/S3 backup driver.
    """
    volume = require_volume(db, ref, current)
    refuse_while_moving(volume, "back up")  # the old volume goes when the move is done
    server = snapshot_server(volume)
    backup_id = new_id()
    name = payload.name or f"backup-{volume.name}"
    object_key = f"volumes/{volume.project_id or 'default'}/{backup_id}.{'qcow2' if volume.backend == 'nfs' else 'raw'}"

    backup = VolumeBackup(
        id=backup_id,
        name=name,
        volume_id=volume.id,
        size_gb=volume.size_gb,
        status="creating",
        backend=volume.backend,
        object_key=object_key,
        project_id=volume.project_id or current.get("project_id"),
        encryption_key_id=volume.encryption_key_id,  # the object is the LUKS container as it is on the volume: only this key opens it
        bootable=bool(volume.bootable),
        used_by=volume.used_by,
        filesystem=volume.filesystem,
        image_id=volume.image_id,
    )
    db.add(backup)
    db.commit()
    db.refresh(backup)

    clients.cast_to_worker("backup_volume", {
        "backup_id":   backup_id,
        "volume_id":   volume.id,
        "volume_path": volume.path,
        "backend":     volume.backend,
        "size_gb":     volume.size_gb,
        "object_key":  object_key,
        **({"server": server} if server else {}),
    })
    return _backup_to_dict(backup)


def _backup_to_dict(b: VolumeBackup) -> dict:
    return obj_to_dict(b)  # leaves out the key id and says `encrypted`


@router.get("/backups")
def list_backups(current: CurrentUser, db: DB):
    q = select(VolumeBackup)
    if current.get("role") != "admin":
        q = q.where(VolumeBackup.project_id == current.get("project_id"))
    return {"items": [_backup_to_dict(b) for b in db.scalars(q.order_by(VolumeBackup.created_at.desc())).all()]}


@router.get("/internal/backups", dependencies=[InternalAuth])
def internal_backups(db: DB):
    """Every backup, for billing."""
    return {"items": [{"id": b.id, "name": b.name, "project_id": b.project_id, "size_gb": b.size_gb, "status": b.status, "created_at": b.created_at}
                      for b in db.scalars(select(VolumeBackup))]}


@router.get("/backups/{backup_id}")
def show_backup(backup_id: str, current: UserOrInternal, db: DB):
    b = db.get(VolumeBackup, backup_id)
    if not b or not can_access(b.project_id, current):
        raise HTTPException(status_code=404, detail=f"backup '{backup_id}' not found")
    return _backup_to_dict(b)


def _backup(db, backup_id: str, current: dict) -> VolumeBackup:
    """The backup, which no other request deletes or restores until the commit."""
    b = db.get(VolumeBackup, backup_id, with_for_update=True)
    if not b or not can_access(b.project_id, current):
        raise HTTPException(status_code=404, detail=f"backup '{backup_id}' not found")
    return b


@router.delete("/backups/{backup_id}", status_code=202)
def delete_backup(backup_id: str, current: Annotated[dict, Depends(policy.require("block-store:backup:delete"))], db: DB):
    b = _backup(db, backup_id, current)
    if name := db.scalar(select(Volume.name).where(Volume.backup_id == b.id, Volume.status == "creating").order_by(Volume.created_at).limit(1)):
        raise HTTPException(status_code=409, detail=f"volume '{name}' is being made from the backup; wait for it, or delete it")
    b.status = "deleting"
    db.commit()
    keys.release(db, b.encryption_key_id, backup_id=b.id)  # a volume, snapshot or other backup may still need the key
    clients.cast_to_worker("delete_backup", {
        "backup_id":  backup_id,
        "object_key": b.object_key,
    })
    return {"status": "deleting", "id": backup_id}


@router.post("/backups/{backup_id}/restore", status_code=202)
def restore_backup(backup_id: str, payload: RestoreIn, current: Annotated[dict, Depends(policy.require("block-store:backup:restore"))], db: DB):
    """Restore a backup into a new volume."""
    b = _backup(db, backup_id, current)
    if b.status != "available":
        raise HTTPException(status_code=409, detail=f"backup not available (status={b.status})")
    name, project_id = payload.name or f"restore-{b.name}", current.get("project_id")
    if name_taken(db, Volume, name, project_id):
        raise HTTPException(status_code=409, detail=f"volume '{name}' already exists")
    check_volume_quota(db, project_id, 1, b.size_gb)

    new_vol_id = new_id()
    vol = Volume(
        id=new_vol_id,
        name=name,
        backup_id=b.id,
        size_gb=b.size_gb,
        status="creating",
        backend=b.backend,
        host=pick_lvm_host(db) if b.backend == "lvm" else None,
        volume_type=payload.volume_type,
        project_id=project_id,
        encryption_key_id=b.encryption_key_id,  # the same container, so the same key
        bootable=bool(b.bootable),  # NULL: a backup made before it kept the flag (os-set_bootable sets it)
        image_id=b.image_id,
        used_by=b.used_by,
        filesystem=b.filesystem,
    )
    db.add(vol)
    db.commit()
    db.refresh(vol)

    clients.cast_to_worker("restore_backup", {
        "backup_id":  backup_id,
        "object_key": b.object_key,
        "volume_id":  new_vol_id,
        "backend":    b.backend,
        "size_gb":    b.size_gb,
        **({"encrypted": True} if b.encryption_key_id else {}),  # the container is restored as it is: no key is needed, no resize
    })
    return obj_to_dict(vol)
