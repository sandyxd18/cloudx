"""Volume groups (M2 part 4): what the routes of /group-types, /groups, /group-snapshots and the consistency-group aliases
share. A group belongs to one project and allows some volume types; its members point at it (volumes.group_id), so a
volume is in one group at most. A group snapshot is a snapshot of each member (snapshots.group_snapshot_id). A group or
group snapshot that is `creating` settles when it is read: `available` once all its volumes or snapshots are, `error`
(with the reason) as soon as one failed."""
import json

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .lookups import require_group_type, require_volume
from .models import GroupSnapshot, GroupType, Snapshot, Volume, VolumeGroup, VolumeQuota, VolumeType
from .serializers import _fmt_ts

MEMBER_OK = ("available", "in-use")   # what a volume may be to join a group or be part of its snapshot
DEFAULT_GROUPS_QUOTA = 10
_TRUE, _FALSE = {"true", "1", "yes", "on"}, {"false", "0", "no", "off"}


# ── group types ────────────────────────────────────────────────────────────────

def parse_specs(specs: dict) -> dict:
    """The specs to store: `consistent_snapshot` as a bool (true/false, yes/no, 1/0 are taken); others as given."""
    out = dict(specs)
    if "consistent_snapshot" in out:
        value = out["consistent_snapshot"]
        if isinstance(value, str) and value.strip().lower() in _TRUE | _FALSE:
            value = value.strip().lower() in _TRUE
        if not isinstance(value, bool):
            raise HTTPException(status_code=400, detail="consistent_snapshot must be true or false")
        out["consistent_snapshot"] = value
    return out


def specs_of(group_type: GroupType | None) -> dict:
    return json.loads(group_type.specs or "{}") if group_type else {}


def is_consistent(group_type: GroupType | None) -> bool:
    return bool(specs_of(group_type).get("consistent_snapshot"))


def group_type_dict(gt: GroupType) -> dict:
    return {"id": gt.id, "name": gt.name, "description": gt.description, "specs": specs_of(gt),
            "consistent_snapshot": is_consistent(gt), "created_at": _fmt_ts(gt.created_at)}


# ── groups ─────────────────────────────────────────────────────────────────────

def allowed_types(group: VolumeGroup) -> list[str]:
    return json.loads(group.volume_types or "[]")


def refuse_type_outside(group: VolumeGroup, type_name: str | None) -> None:
    """409 when the group does not allow the volume type. A volume of no type (made before volume types) has nothing to
    check and may join any group."""
    allowed = allowed_types(group)
    if type_name is not None and type_name not in allowed:
        raise HTTPException(status_code=409, detail=f"volume type '{type_name}' is not one that group '{group.name}' "
                                                    f"allows ({', '.join(allowed) or 'none'})")


def resolve_volume_types(db: Session, refs: list[str]) -> list[str]:
    """Names of the volume types `refs` (ids or names), in order and once each; an unknown one is a 400."""
    names: list[str] = []
    for ref in refs:
        vt = db.get(VolumeType, ref) or db.scalar(select(VolumeType).where(VolumeType.name == ref))
        if vt is None:
            raise HTTPException(status_code=400, detail=f"volume type '{ref}' not found")
        if vt.name not in names:
            names.append(vt.name)
    return names


def members(db: Session, group: VolumeGroup) -> list[Volume]:
    return list(db.scalars(select(Volume).where(Volume.group_id == group.id).order_by(Volume.created_at, Volume.id)).all())


def settle_group(db: Session, group: VolumeGroup) -> None:
    if group.status != "creating":
        return
    vols = members(db, group)
    failed = [v for v in vols if v.status == "error"]
    if failed:
        group.status = "error"
        group.error_message = "; ".join(f"volume {v.name}: {v.error_message or 'failed'}" for v in failed)
    elif vols and all(v.status in MEMBER_OK for v in vols):
        group.status = "available"
    else:
        return
    db.commit()


def group_dict(db: Session, group: VolumeGroup) -> dict:
    settle_group(db, group)
    gt = db.get(GroupType, group.group_type_id)
    return {"id": group.id, "name": group.name, "description": group.description, "status": group.status,
            "project_id": group.project_id, "group_type_id": group.group_type_id, "group_type": gt.name if gt else None,
            "consistent_snapshot": is_consistent(gt), "volume_types": allowed_types(group),
            "volumes": [v.id for v in members(db, group)], "error_message": group.error_message,
            "created_at": _fmt_ts(group.created_at)}


def check_groups_quota(db: Session, project_id: str | None) -> None:
    quota = db.get(VolumeQuota, project_id) if project_id else None
    limit = quota.groups if quota is not None and quota.groups is not None else DEFAULT_GROUPS_QUOTA
    used = db.scalar(select(func.count(VolumeGroup.id)).where(VolumeGroup.project_id == project_id))
    if used >= limit:
        raise HTTPException(status_code=413, detail=f"group quota exceeded: {used}/{limit} groups")


def add_named(db: Session, row, what: str) -> None:
    """Write a new group, group type or group snapshot; a name already in use (per project, or cloud-wide for a type) is a 409."""
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"{what} already exists") from None
    db.refresh(row)


def joining(db: Session, group: VolumeGroup, refs: list[str], current: dict, widen: bool = False) -> list[Volume]:
    """The volumes `refs` checked for joining `group`, nothing written: of the group's project, in no other group, of a
    type the group allows (with `widen`, the consistency-group alias: the type is added to the group instead), and
    available or in use."""
    vols = []
    for ref in refs:
        volume = require_volume(db, ref, current)
        if volume.project_id != group.project_id:
            raise HTTPException(status_code=409, detail=f"volume '{ref}' belongs to another project than the group")
        if volume.group_id and volume.group_id != group.id:
            other = db.get(VolumeGroup, volume.group_id)
            raise HTTPException(status_code=409, detail=f"volume '{volume.name}' is in group "
                                                        f"'{other.name if other else volume.group_id}'")
        if widen and volume.volume_type and volume.volume_type not in allowed_types(group):
            group.volume_types = json.dumps(allowed_types(group) + [volume.volume_type])
        refuse_type_outside(group, volume.volume_type)
        if volume.status not in MEMBER_OK:
            raise HTTPException(status_code=409, detail=f"volume '{volume.name}' is {volume.status}")
        vols.append(volume)
    return vols


def add_volumes(db: Session, group: VolumeGroup, refs: list[str], current: dict, widen: bool = False) -> None:
    if group.status != "available":
        raise HTTPException(status_code=409, detail=f"group '{group.name}' is {group.status}")
    for volume in joining(db, group, refs, current, widen):
        volume.group_id = group.id
    db.commit()


def remove_volumes(db: Session, group: VolumeGroup, refs: list[str], current: dict) -> None:
    vols = []
    for ref in refs:
        volume = require_volume(db, ref, current)
        if volume.group_id != group.id:
            raise HTTPException(status_code=409, detail=f"volume '{volume.name}' is not in group '{group.name}'")
        vols.append(volume)
    for volume in vols:
        volume.group_id = None
    db.commit()


def default_group_type(db: Session, ref: str | None) -> GroupType:
    return require_group_type(db, ref or "default")


# ── group snapshots ────────────────────────────────────────────────────────────

def snapshot_members(db: Session, gs: GroupSnapshot) -> list[Snapshot]:
    return list(db.scalars(select(Snapshot).where(Snapshot.group_snapshot_id == gs.id).order_by(Snapshot.name)).all())


def settle_group_snapshot(db: Session, gs: GroupSnapshot) -> None:
    if gs.status != "creating":
        return
    snaps = snapshot_members(db, gs)
    failed = [s for s in snaps if s.status == "error"]
    if failed:
        gs.status = "error"
        gs.error_message = "; ".join(f"snapshot {s.name} of volume {s.volume_id} failed" for s in failed)
    elif snaps and all(s.status == "available" for s in snaps):
        gs.status = "available"
    else:
        return
    db.commit()


def group_snapshot_dict(db: Session, gs: GroupSnapshot) -> dict:
    settle_group_snapshot(db, gs)
    return {"id": gs.id, "name": gs.name, "description": gs.description, "group_id": gs.group_id, "status": gs.status,
            "project_id": gs.project_id, "snapshots": [s.id for s in snapshot_members(db, gs)],
            "error_message": gs.error_message, "created_at": _fmt_ts(gs.created_at)}
