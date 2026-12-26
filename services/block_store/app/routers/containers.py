"""What container-api and the container workers ask about volumes."""
import requests
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from shared.auth_middleware import InternalAuth
from sqlalchemy import func, update

from .. import clients
from ..containers import refuse_for_container
from ..db import DB
from ..lookups import require_volume, volume_qos
from ..models import Volume

router = APIRouter(dependencies=[InternalAuth])


class ContainerRef(BaseModel):
    container_id: str


class ExportIn(ContainerRef):
    initiator_iqn: str


def _held(db, volume_id: str, container_id: str) -> Volume:
    volume = require_volume(db, volume_id)
    if volume.attached_to_container_id != container_id:
        raise HTTPException(409, "the volume is not attached to this container")
    return volume


@router.post("/internal/volumes/{ref}/attach-container")
def attach_container(ref: str, body: ContainerRef, db: DB):
    volume = require_volume(db, ref)
    refuse_for_container(volume)
    taken = db.execute(update(Volume).where(
        Volume.id == volume.id, Volume.status == "available", Volume.attached_to_server_id.is_(None), Volume.attached_to_container_id.is_(None),
    ).values(status="in-use", attached_to_container_id=body.container_id, used_by=func.coalesce(Volume.used_by, "container")))
    db.commit()
    if not taken.rowcount:
        db.refresh(volume)
        raise HTTPException(409, f"volume '{volume.name}' is {volume.status}, not available")
    db.refresh(volume)
    clients.publish_event("volume.attach", {"volume_id": volume.id, "project_id": volume.project_id, "container_id": body.container_id})
    return {"id": volume.id, "host": volume.host, "backend": volume.backend}


@router.post("/internal/volumes/{ref}/detach-container")
def detach_container(ref: str, body: ContainerRef, db: DB):
    """Its node has let go of it. Nothing happens when the container does not have it (any more)."""
    freed = db.execute(update(Volume).where(Volume.id == ref, Volume.attached_to_container_id == body.container_id)
                       .values(status="available", attached_to_container_id=None))
    db.commit()
    if freed.rowcount:
        volume = db.get(Volume, ref)
        clients.publish_event("volume.detach", {"volume_id": ref, "project_id": volume.project_id, "container_id": body.container_id})
    return {"detached": bool(freed.rowcount)}


@router.get("/internal/volumes/{ref}/for-container/{container_id}")
def volume_for_container(ref: str, container_id: str, db: DB):
    """What a node needs to mount it, as long as the container has it."""
    volume = _held(db, ref, container_id)
    return {"id": volume.id, "path": volume.path, "backend": volume.backend or "lvm", "host": volume.host, "size_gb": volume.size_gb,
            "used_by": volume.used_by, "filesystem": volume.filesystem, "encryption_key_id": volume.encryption_key_id, **volume_qos(db, volume)}


@router.post("/internal/volumes/{ref}/formatted")
def volume_formatted(ref: str, body: ContainerRef, db: DB):
    """There is a filesystem on it: from now on nobody makes another one."""
    _held(db, ref, body.container_id).filesystem = "ext4"
    db.commit()
    return {"ok": True}


@router.post("/internal/volumes/{ref}/export-container")
def export_container(ref: str, body: ExportIn, db: DB):
    """Let a node reach an LVM volume of another node over iSCSI."""
    return _storage(_held(db, ref, body.container_id), "export_volume", body.initiator_iqn)


@router.post("/internal/volumes/{ref}/unexport-container")
def unexport_container(ref: str, body: ExportIn, db: DB):
    return _storage(_held(db, ref, body.container_id), "unexport_volume", body.initiator_iqn)


def _storage(volume: Volume, method: str, initiator: str) -> dict:
    try:
        return clients.call_worker(volume.host, method, {"volume_id": volume.id, "initiator_iqn": initiator}, timeout=60)
    except (RuntimeError, OSError, TimeoutError, requests.RequestException) as exc:
        raise HTTPException(502, f"storage node {volume.host}: {exc}"[:300]) from None
