"""Where a volume's replica is, and the messages that sync or remove it. Used by the replication routes, the volume delete
and the sync schedule."""
from datetime import datetime, timedelta

from fastapi import HTTPException

from . import clients
from .lookups import _resolve_volume_type
from .models import Volume

LOST_AFTER = timedelta(days=1)   # a sync `replicating` for longer is taken for lost: another one may start
ACTIVE = ("enabled", "replicating", "synced", "error")   # a replica exists (or is being made)


def target_backend(db, volume: Volume) -> str:
    """The backend of the volume's replica, from its target type (a replica made before the target type existed is LVM)."""
    vt = _resolve_volume_type(db, volume.replication_target_type) if volume.replication_target_type else None
    return vt.backend if vt else "lvm"


def sync_message(volume: Volume, target: dict, full: bool) -> dict:
    """`replica_sync`, routed to the worker that reads the source: the node of an LVM volume; for a Ceph volume the node of
    an LVM replica (which then writes its own LV), else any worker."""
    route = volume.host if volume.backend == "lvm" else target["host"]
    return {"volume_id": volume.id, "size_gb": volume.size_gb, "host": route, "full": full,
            "source": {"backend": volume.backend, "host": volume.host, "path": volume.path}, "target": target}


def start_sync(db, volume: Volume, full: bool) -> None:
    now = datetime.utcnow()
    volume.replication_status = "replicating"
    volume.replication_started_at = now
    volume.replication_error = None
    if volume.replication_interval:
        volume.replication_next_at = now + timedelta(minutes=volume.replication_interval)
    db.commit()
    db.refresh(volume)
    clients.cast_to_worker("replica_sync", sync_message(volume, target_of(db, volume), full))


def target_of(db, volume: Volume) -> dict:
    backend = target_backend(db, volume)
    return {"backend": backend, "host": volume.replication_target if backend == "lvm" else None}


def sync_running(volume: Volume) -> bool:
    started = volume.replication_started_at
    return volume.replication_status == "replicating" and bool(started) and datetime.utcnow() - started < LOST_AFTER


def delete_replica(db, volume: Volume) -> None:
    """Tell the worker where the replica is to remove it (the volume is being deleted or its replication disabled)."""
    target = target_of(db, volume)
    clients.cast_to_worker("replica_delete", {"volume_id": volume.id, "host": target["host"], "target": target})


def refuse_while_replicating(volume: Volume, what: str) -> None:
    if sync_running(volume) or volume.replication_status == "failing-over":
        raise HTTPException(status_code=409, detail=f"cannot {what} the volume while its replication is "
                                                    f"{volume.replication_status}; wait for it to end")
