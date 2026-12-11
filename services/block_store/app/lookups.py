from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import STORAGE_CEPH_RBD_DRIVER, STORAGE_LVM_DRIVER, STORAGE_NFS_DRIVER
from shared.domain import owns
from .models import GroupSnapshot, GroupType, Snapshot, Volume, VolumeGroup, VolumeType


def by_name(db: Session, model, ref: str, current: dict | None, label: str, project_of=lambda row: row.project_id):
    """The row named `ref` among those the caller may see (names are unique per project): the caller's own project
    first, then the others it may see. Two candidates left is a 409 (the id is needed); none is None."""
    rows = [r for r in db.scalars(select(model).where(model.name == ref)).all() if can_access(project_of(r), current)]
    own = current.get("project_id") if current else None
    mine = [r for r in rows if own and project_of(r) == own]
    pick = mine or rows
    if len(pick) > 1:
        raise HTTPException(status_code=409, detail=f"several {label}s are named '{ref}'; use the id")
    return pick[0] if pick else None


def name_taken(db: Session, model, name: str, project_id: str | None, but: str | None = None) -> bool:
    """Whether `name` is already used in `project_id` (the scope of a name)."""
    q = select(model.id).where(model.name == name,
                               model.project_id.is_(None) if project_id is None else model.project_id == project_id)
    if but:
        q = q.where(model.id != but)
    return db.scalar(q) is not None


def get_volume(db: Session, ref: str, current: dict | None = None):
    """By id, else by name among the volumes `current` may see (None: an internal caller, who sees them all)."""
    return db.get(Volume, ref) or by_name(db, Volume, ref, current, "volume")


def volume_qos(db: Session, volume: Volume) -> dict:
    """`max_iops` and `max_throughput` (MB/s) of the volume's type, or None for both when the volume has no type or its
    type is gone. Read when the volume is attached or built into a server, so a change of the type applies from then on."""
    vt = db.scalar(select(VolumeType).where(VolumeType.name == volume.volume_type)) if volume.volume_type else None
    return {"max_iops": vt.max_iops if vt else None, "max_throughput": vt.max_throughput if vt else None}


def can_access(project_id: str | None, current: dict | None) -> bool:
    """Admins (and internal callers, current=None) see everything; others only the projects they may see. A row without
    a project (kept from versions that did not record one) is for admins and internal callers only."""
    return current is None or owns(current, project_id)


def require_volume(db: Session, ref: str, current: dict | None = None) -> Volume:
    volume = get_volume(db, ref, current)
    if not volume or not can_access(volume.project_id, current):
        raise HTTPException(status_code=404, detail=f"volume '{ref}' not found")
    return volume


def snapshot_project(db: Session, snapshot: Snapshot) -> str | None:
    """The project of a snapshot: its own column, else (rows from before it existed) its volume's. A snapshot without
    either is for admins and internal callers only."""
    if snapshot.project_id:
        return snapshot.project_id
    vol = db.get(Volume, snapshot.volume_id)
    return vol.project_id if vol else None


def get_snapshot(db: Session, ref: str, current: dict | None = None):
    return db.get(Snapshot, ref) or by_name(db, Snapshot, ref, current, "snapshot", lambda s: snapshot_project(db, s))


def require_snapshot(db: Session, ref: str, current: dict | None = None) -> Snapshot:
    snapshot = get_snapshot(db, ref, current)
    if snapshot and not can_access(snapshot_project(db, snapshot), current):
        snapshot = None
    if not snapshot:
        raise HTTPException(status_code=404, detail=f"snapshot '{ref}' not found")
    return snapshot


def snapshot_host(snapshot: Snapshot, volume: Volume | None) -> str | None:
    """The storage node that holds the snapshot: the one it stayed on when its volume moved, else its volume's. None (any
    worker) when only other backends than LVM are involved, which have no home node."""
    if (snapshot.backend or "lvm") != "lvm":
        return None
    return snapshot.host or (volume.host if volume else None)


def _resolve_volume_type(db: Session, type_name: str | None) -> VolumeType:
    if type_name:
        vt = db.scalar(select(VolumeType).where(VolumeType.name == type_name))
        if not vt:
            available = db.scalars(select(VolumeType.name)).all()
            hint = f"Available types: {', '.join(available)}" if available else "No volume types have been created yet."
            raise HTTPException(
                status_code=400,
                detail=f"Volume type '{type_name}' not found. {hint}"
            )
        return vt

    vt = db.scalar(select(VolumeType).order_by(VolumeType.name))
    if not vt:
        raise HTTPException(
            status_code=400,
            detail=(
                "No volume types are configured. "
                "An admin must create at least one volume type before creating volumes. "
                "Example: cloudx volume-type create gp2 --backend lvm --disk-type sata_ssd --max-iops 3000 --max-throughput 125"
            ),
        )
    return vt


def _validate_backend(vt: VolumeType) -> None:
    if vt.backend == "lvm" and not STORAGE_LVM_DRIVER:
        raise HTTPException(status_code=400, detail="LVM driver is disabled (STORAGE_LVM_DRIVER=false)")
    if vt.backend == "ceph" and not STORAGE_CEPH_RBD_DRIVER:
        raise HTTPException(status_code=400, detail="Ceph driver is disabled (STORAGE_CEPH_RBD_DRIVER=false)")
    if vt.backend == "nfs" and not STORAGE_NFS_DRIVER:
        raise HTTPException(status_code=400, detail="NFS driver is disabled (STORAGE_NFS_DRIVER=false)")


def next_target_device(db: Session, server_id: str) -> str:
    used = set(
        item for item in db.scalars(
            select(Volume.target_device).where(
                Volume.attached_to_server_id == server_id,
                Volume.target_device.is_not(None),
            )
        ).all()
        if item
    )
    for letter in "bcdefghijklmnopqrstuvwxyz":
        candidate = f"sd{letter}"
        if candidate not in used:
            return candidate
    raise HTTPException(status_code=409, detail="no available disk target devices for server")


def require_group_type(db: Session, ref: str) -> GroupType:
    """By id or name (names are unique in the whole cloud); every user may see the group types."""
    gt = db.get(GroupType, ref) or db.scalar(select(GroupType).where(GroupType.name == ref))
    if not gt:
        raise HTTPException(status_code=404, detail=f"group type '{ref}' not found")
    return gt


def require_group(db: Session, ref: str, current: dict | None = None, label: str = "group") -> VolumeGroup:
    group = db.get(VolumeGroup, ref) or by_name(db, VolumeGroup, ref, current, label)
    if not group or not can_access(group.project_id, current):
        raise HTTPException(status_code=404, detail=f"{label} '{ref}' not found")
    return group


def require_group_snapshot(db: Session, ref: str, current: dict | None = None, label: str = "group snapshot") -> GroupSnapshot:
    snap = db.get(GroupSnapshot, ref) or by_name(db, GroupSnapshot, ref, current, label)
    if not snap or not can_access(snap.project_id, current):
        raise HTTPException(status_code=404, detail=f"{label} '{ref}' not found")
    return snap
