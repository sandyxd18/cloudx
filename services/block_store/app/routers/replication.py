"""Volume replication: one replica per volume, on the LVM of another storage node, on Ceph or on NFS (its volume type says
which). A sync sends only the 4 MiB chunks that differ between a snapshot of the volume and the replica; a failover turns
the replica into the volume, which then has the replica's backend and type. See docs/storage-backends.md."""
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from shared import policy

from .. import clients
from ..db import DB
from ..groups import allowed_types
from ..lookups import _resolve_volume_type, _validate_backend, require_volume
from ..models import Volume, VolumeGroup
from ..schemas import ReplicationEnableIn, ReplicationSetIn, ReplicationSyncIn
from ..serializers import obj_to_dict
from ..replicas import delete_replica, start_sync, sync_running, target_of
from ..service import lvm_hosts

router = APIRouter()

SOURCES = ("lvm", "ceph")
TARGETS = ("lvm", "ceph", "nfs")

Replicate = Annotated[dict, Depends(policy.require("block-store:volume:replicate"))]
Failover = Annotated[dict, Depends(policy.require("block-store:volume:failover"))]


def _enable_refusal(db, volume: Volume, payload: ReplicationEnableIn) -> tuple[int, str] | None:
    if volume.replication_status not in (None, "disabled", "failed-over"):
        return 409, f"replication is already enabled (it is {volume.replication_status}); disable it first"
    if volume.status not in ("available", "in-use"):
        return 409, f"the volume must be available or in-use (it is {volume.status})"
    if volume.backend == "nfs":
        return 409, "replication of NFS volumes is not supported yet"
    if volume.backend not in SOURCES:
        return 409, f"replication supports LVM and Ceph volumes, this one is {volume.backend}"
    if volume.backend == "lvm" and not volume.host:
        return 409, "the volume has no storage node recorded"
    vt = _resolve_volume_type(db, payload.target_type or volume.volume_type)
    _validate_backend(vt)
    if vt.backend not in TARGETS:
        return 400, f"a replica goes to LVM, Ceph or NFS, not {vt.backend}"
    if vt.backend == "lvm":
        if not payload.target:
            return 400, "an LVM replica needs the storage node it goes to (target)"
        if payload.target not in lvm_hosts():
            return 400, f"'{payload.target}' is not an LVM storage node (BLOCK_STORE_LVM_HOSTS)"
        if volume.backend == "lvm" and payload.target == volume.host:
            return 400, "the replica cannot be on the same node as the volume"
    elif payload.target:
        return 400, "a storage node (target) is named only for an LVM target"
    elif vt.backend == volume.backend:
        return 400, f"the replica cannot be on the same storage as the volume ({vt.backend})"
    if volume.encryption_key_id and vt.backend == "nfs":
        return 409, "an encrypted volume cannot be replicated to NFS"
    if volume.group_id:
        group = db.get(VolumeGroup, volume.group_id)
        if group and vt.name not in allowed_types(group):
            return 409, (f"volume type '{vt.name}' is not one that group '{group.name}' allows; a failover would take the "
                         "volume out of it")
    return None


@router.post("/volumes/{ref}/enable-replication")
def enable_volume_replication(ref: str, payload: ReplicationEnableIn, current: Replicate, db: DB):
    volume = require_volume(db, ref, current)
    if refusal := _enable_refusal(db, volume, payload):
        raise HTTPException(status_code=refusal[0], detail=refusal[1])
    vt = _resolve_volume_type(db, payload.target_type or volume.volume_type)
    volume.replication_target = payload.target if vt.backend == "lvm" else None
    volume.replication_target_type = vt.name
    volume.replication_mode = payload.mode
    volume.replication_interval = payload.interval
    volume.replication_next_at = None
    volume.last_replication_bytes = None
    volume.last_replicated_at = None
    start_sync(db, volume, full=True)
    return obj_to_dict(volume)


@router.post("/volumes/{ref}/set-replication")
def set_volume_replication(ref: str, payload: ReplicationSetIn, current: Replicate, db: DB):
    volume = require_volume(db, ref, current)
    if volume.replication_status in (None, "disabled", "failed-over"):
        raise HTTPException(status_code=400, detail="replication is not enabled for this volume")
    volume.replication_interval = payload.interval
    volume.replication_next_at = datetime.utcnow() + timedelta(minutes=payload.interval) if payload.interval else None
    db.commit()
    db.refresh(volume)
    return obj_to_dict(volume)


@router.post("/volumes/{ref}/sync-replication")
def sync_volume_replication(ref: str, current: Replicate, db: DB, payload: ReplicationSyncIn | None = None):
    volume = require_volume(db, ref, current)
    if volume.replication_status not in ("synced", "error", "replicating"):
        raise HTTPException(status_code=400, detail="replication is not enabled for this volume")
    if sync_running(volume):
        raise HTTPException(status_code=409, detail="a sync of this volume is running; wait for it to end")
    if volume.status not in ("available", "in-use"):
        raise HTTPException(status_code=409, detail=f"the volume must be available or in-use (it is {volume.status})")
    start_sync(db, volume, full=bool(payload and payload.full))
    return {"status": "replicating", "volume_id": volume.id,
            "last_replicated_at": volume.last_replicated_at.isoformat() if volume.last_replicated_at else None}


@router.post("/volumes/{ref}/failover")
def failover_volume_replication(ref: str, current: Failover, db: DB, force: bool = False):
    """The replica becomes the volume. From a failed sync (`force`) the replica goes back to its last good sync first."""
    volume = require_volume(db, ref, current)
    if volume.status == "in-use" or volume.attached_to_server_id:
        raise HTTPException(status_code=409, detail="detach the volume before a failover: the guest would keep the old disk")
    if volume.status != "available":
        raise HTTPException(status_code=409, detail=f"the volume must be available (it is {volume.status})")
    status = volume.replication_status
    if status not in ("synced", "error"):
        raise HTTPException(status_code=409, detail=f"replication status must be synced to failover, current is {status}")
    if not volume.last_replicated_at:
        raise HTTPException(status_code=409, detail="the replica was never synced; there is nothing to fail over to")
    target = target_of(db, volume)
    if status == "error":
        if not force:
            raise HTTPException(status_code=409, detail="the last sync failed: force=true goes back to the last good sync")
        if target["backend"] == "nfs":
            raise HTTPException(status_code=409, detail="the last sync to NFS failed and an NFS replica keeps no copy of the "
                                                        "last good sync; sync again first")
    volume.status = "migrating"   # nothing attaches, deletes or moves it until the worker is done
    volume.replication_status = "failing-over"
    db.commit()
    clients.cast_to_worker("replica_promote", {
        "volume_id": volume.id, "host": target["host"], "rollback": status == "error",
        "target": {**target, "type": volume.replication_target_type},
        "old": {"backend": volume.backend, "host": volume.host, "path": volume.path},
    })
    return JSONResponse(status_code=202, content={"status": "failing-over", "id": volume.id,
                                                  "replication_target": volume.replication_target,
                                                  "replication_target_type": volume.replication_target_type})


@router.post("/volumes/{ref}/disable-replication")
def disable_volume_replication(ref: str, current: Replicate, db: DB):
    volume = require_volume(db, ref, current)
    if sync_running(volume) or volume.replication_status == "failing-over":
        raise HTTPException(status_code=409, detail=f"replication is {volume.replication_status}; wait for it to end")
    if volume.replication_status in ("synced", "error", "replicating", "enabled"):
        delete_replica(db, volume)
    volume.replication_status = "disabled"
    volume.replication_target = None
    volume.replication_target_type = None
    volume.replication_interval = None
    volume.replication_next_at = None
    db.commit()
    return {"status": "disabled", "replication_status": "disabled", "id": volume.id}
