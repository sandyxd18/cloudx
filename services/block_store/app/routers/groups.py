"""/group-types (admins make them, everybody reads them), /groups and /group-snapshots. See ..groups for the rules."""
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from shared import policy
from shared.auth_middleware import CurrentUser
from sqlalchemy import select

from .. import clients
from .. import groups as g
from ..db import DB
from ..replicas import refuse_while_replicating
from ..lookups import can_access, name_taken, require_group, require_group_snapshot, require_group_type
from ..models import GroupSnapshot, GroupType, Snapshot, Volume, VolumeGroup
from ..schemas import GroupIn, GroupSnapshotIn, GroupTypeIn, GroupTypeUpdateIn, GroupUpdateIn, VolumeInternalIn
from ..service import (
    _create_volume_record,
    _do_create_snapshot,
    check_volume_quota,
    refuse_if_migrating,
    refuse_if_snapshots,
    refuse_while_moving,
    snapshot_record,
    snapshot_server,
    start_snapshot_delete,
    start_volume_delete,
)

router = APIRouter()


# ── group types ────────────────────────────────────────────────────────────────

@router.post("/group-types", status_code=201)
def create_group_type(payload: GroupTypeIn, _: Annotated[dict, Depends(policy.require("block-store:group-type:create"))], db: DB):
    gt = GroupType(name=payload.name, description=payload.description, specs=json.dumps(g.parse_specs(payload.specs)))
    g.add_named(db, gt, f"group type '{payload.name}'")
    return g.group_type_dict(gt)


@router.get("/group-types")
def list_group_types(_: CurrentUser, db: DB):
    return {"group_types": [g.group_type_dict(t) for t in db.scalars(select(GroupType).order_by(GroupType.name)).all()]}


@router.get("/group-types/{ref}")
def show_group_type(ref: str, _: CurrentUser, db: DB):
    return g.group_type_dict(require_group_type(db, ref))


@router.patch("/group-types/{ref}")
def update_group_type(ref: str, payload: GroupTypeUpdateIn,
                      _: Annotated[dict, Depends(policy.require("block-store:group-type:update"))], db: DB):
    gt = require_group_type(db, ref)
    if payload.name is not None and payload.name != gt.name:
        if db.scalar(select(GroupType.id).where(GroupType.name == payload.name)):
            raise HTTPException(status_code=409, detail=f"group type '{payload.name}' already exists")
        gt.name = payload.name
    if payload.description is not None:
        gt.description = payload.description
    if payload.specs is not None:
        gt.specs = json.dumps(g.parse_specs(payload.specs))
    db.commit()
    return g.group_type_dict(gt)


@router.delete("/group-types/{ref}")
def delete_group_type(ref: str, _: Annotated[dict, Depends(policy.require("block-store:group-type:delete"))], db: DB):
    gt = require_group_type(db, ref)
    if db.scalar(select(VolumeGroup.id).where(VolumeGroup.group_type_id == gt.id).limit(1)):
        raise HTTPException(status_code=409, detail=f"group type '{gt.name}' is used by groups")
    db.delete(gt)
    db.commit()
    return {"status": "deleted", "id": gt.id}


# ── groups ─────────────────────────────────────────────────────────────────────

def _copies(db, payload: GroupIn, current: dict) -> tuple[GroupType, list[str], list[VolumeInternalIn]]:
    """For a group made from a group snapshot or another group: its type, the volume types it allows, and the volumes
    to make in it (named `<group>-<source volume>`)."""
    if payload.group_snapshot:
        gs = require_group_snapshot(db, payload.group_snapshot, current)
        g.settle_group_snapshot(db, gs)
        if gs.status != "available":
            raise HTTPException(status_code=409, detail=f"group snapshot '{gs.name}' is {gs.status}")
        source = db.get(VolumeGroup, gs.group_id)
        types = g.allowed_types(source) if source else []
        items = []
        for snap in g.snapshot_members(db, gs):
            volume = db.get(Volume, snap.volume_id)
            vtype = volume.volume_type if volume else (types[0] if types else None)
            items.append(VolumeInternalIn(name=f"{payload.name}-{volume.name if volume else snap.id[:8]}",
                                          size_gb=snap.size_gb, snapshot_id=snap.id, volume_type=vtype))
    else:
        source = require_group(db, payload.source_group, current)
        g.settle_group(db, source)
        if source.status != "available":
            raise HTTPException(status_code=409, detail=f"group '{source.name}' is {source.status}")
        vols = g.members(db, source)
        if not vols:
            raise HTTPException(status_code=400, detail=f"group '{source.name}' has no volumes")
        for volume in vols:
            if volume.status != "available":
                raise HTTPException(status_code=409, detail=f"volume '{volume.name}' is {volume.status}: "
                                                            "only volumes that are not attached can be cloned")
        types = g.allowed_types(source)
        items = [VolumeInternalIn(name=f"{payload.name}-{v.name}", size_gb=v.size_gb, source_volume_id=v.id,
                                  volume_type=v.volume_type) for v in vols]
    gt = require_group_type(db, payload.group_type) if payload.group_type else (
        db.get(GroupType, source.group_type_id) if source else None) or g.default_group_type(db, None)
    for item in items:
        if item.volume_type and item.volume_type not in types:
            types.append(item.volume_type)
    return gt, types, items


@router.post("/groups", status_code=201)
def create_group(payload: GroupIn, current: Annotated[dict, Depends(policy.require("block-store:group:create"))], db: DB):
    """A group; made from a group snapshot or another group it is `creating` (202) until the new volumes are made."""
    project = current.get("project_id")
    if payload.group_snapshot and payload.source_group:
        raise HTTPException(status_code=400, detail="choose one of group_snapshot and source_group")
    copying = bool(payload.group_snapshot or payload.source_group)
    if copying and payload.volumes:
        raise HTTPException(status_code=400, detail="a group made from a group snapshot or another group gets new volumes; "
                                                    "volumes cannot be given too")
    g.check_groups_quota(db, project)
    if name_taken(db, VolumeGroup, payload.name, project):
        raise HTTPException(status_code=409, detail="group already exists")
    items: list[VolumeInternalIn] = []
    if copying:
        gt, types, items = _copies(db, payload, current)
        seen = set()
        for item in items:
            if item.name in seen or name_taken(db, Volume, item.name, project):
                raise HTTPException(status_code=409, detail=f"volume '{item.name}' already exists")
            seen.add(item.name)
        check_volume_quota(db, project, len(items), sum(i.size_gb for i in items))
    else:
        gt = g.default_group_type(db, payload.group_type)
        types = g.resolve_volume_types(db, payload.volume_types)
        if not types:
            raise HTTPException(status_code=400, detail="volume_types: name at least one volume type the group allows")
    group = VolumeGroup(name=payload.name, description=payload.description, status="creating" if items else "available",
                        project_id=project, group_type_id=gt.id, volume_types=json.dumps(types))
    joining = g.joining(db, group, payload.volumes, current)   # checked before the group is written
    g.add_named(db, group, "group")
    for volume in joining:
        volume.group_id = group.id
    db.commit()
    for item in items:
        try:
            check_volume_quota(db, project, 1, item.size_gb)   # again: the commit before let others in
            _create_volume_record(db, item, project_id=project, current=current, group=group)
        except HTTPException as exc:
            group.status, group.error_message = "error", f"volume {item.name}: {exc.detail}"
            db.commit()
            raise
    body = g.group_dict(db, group)
    return JSONResponse(status_code=202, content=body) if items else body


@router.get("/groups")
def list_groups(current: CurrentUser, db: DB):
    rows = db.scalars(select(VolumeGroup).order_by(VolumeGroup.created_at.desc())).all()
    return {"groups": [g.group_dict(db, r) for r in rows if can_access(r.project_id, current)]}


@router.get("/groups/{ref}")
def show_group(ref: str, current: CurrentUser, db: DB):
    return g.group_dict(db, require_group(db, ref, current))


@router.patch("/groups/{ref}")
def update_group(ref: str, payload: GroupUpdateIn, current: Annotated[dict, Depends(policy.require("block-store:group:update"))],
                 db: DB):
    group = require_group(db, ref, current)
    if payload.name is not None and payload.name != group.name:
        if name_taken(db, VolumeGroup, payload.name, group.project_id, but=group.id):
            raise HTTPException(status_code=409, detail="group already exists")
        group.name = payload.name
    if payload.description is not None:
        group.description = payload.description
    db.commit()
    return g.group_dict(db, group)


@router.post("/groups/{ref}/action")
def group_action(ref: str, payload: dict, current: Annotated[dict, Depends(policy.require("block-store:group:update"))], db: DB):
    """{"add_volumes": {"volumes": [...]}} or {"remove_volumes": {"volumes": [...]}}."""
    group = require_group(db, ref, current)
    if "add_volumes" in payload:
        g.add_volumes(db, group, (payload["add_volumes"] or {}).get("volumes", []), current)
    elif "remove_volumes" in payload:
        g.remove_volumes(db, group, (payload["remove_volumes"] or {}).get("volumes", []), current)
    else:
        raise HTTPException(status_code=400, detail=f"Unknown action: {list(payload.keys())}")
    return g.group_dict(db, group)


def delete_group_row(db, group: VolumeGroup, delete_volumes: bool) -> dict:
    """Refused while the group has group snapshots; with volumes it needs `delete_volumes`, which deletes them too unless
    one is attached, moving or has snapshots."""
    if db.scalar(select(GroupSnapshot.id).where(GroupSnapshot.group_id == group.id).limit(1)):
        raise HTTPException(status_code=409, detail=f"group '{group.name}' has group snapshots; delete them first")
    vols = g.members(db, group)
    if vols and not delete_volumes:
        raise HTTPException(status_code=409, detail=f"group '{group.name}' has {len(vols)} volume(s): remove them from it, "
                                                    "or delete them with it (delete_volumes=true)")
    for volume in vols:
        if volume.status == "in-use" or volume.attached_to_server_id:
            raise HTTPException(status_code=409, detail=f"volume '{volume.name}' is attached; detach it first")
        refuse_while_moving(volume, "delete")
        refuse_while_replicating(volume, "delete")
        refuse_if_snapshots(db, volume)
    for volume in vols:
        start_volume_delete(db, volume)
    group_id = group.id
    db.delete(group)
    db.commit()
    return {"status": "deleted", "id": group_id, "deleted_volumes": [v.id for v in vols]}


@router.delete("/groups/{ref}", status_code=202)
def delete_group(ref: str, current: Annotated[dict, Depends(policy.require("block-store:group:delete"))], db: DB,
                 delete_volumes: bool = False):
    return delete_group_row(db, require_group(db, ref, current), delete_volumes)


# ── group snapshots ────────────────────────────────────────────────────────────

def take_group_snapshot(db, group: VolumeGroup, name: str, description: str | None) -> GroupSnapshot:
    """A snapshot of every member, each named `<name>-<volume>` (`<name>-<volume id>` when that name is taken)."""
    g.settle_group(db, group)
    if group.status != "available":
        raise HTTPException(status_code=409, detail=f"group '{group.name}' is {group.status}")
    vols = g.members(db, group)
    if not vols:
        raise HTTPException(status_code=400, detail=f"group '{group.name}' has no volumes")
    for volume in vols:
        if volume.status not in g.MEMBER_OK:
            raise HTTPException(status_code=409, detail=f"volume '{volume.name}' is {volume.status}")
        refuse_if_migrating(volume)
        snapshot_server(volume)   # a multi-attach NFS volume in use cannot be snapshotted: refused before anything exists
    project = group.project_id
    if name_taken(db, GroupSnapshot, name, project):
        raise HTTPException(status_code=409, detail="group snapshot already exists")
    names: dict[str, str] = {}
    for volume in vols:
        for candidate in (f"{name}-{volume.name}", f"{name}-{volume.id[:8]}"):
            if candidate not in names.values() and not name_taken(db, Snapshot, candidate, project):
                names[volume.id] = candidate
                break
        else:
            raise HTTPException(status_code=409, detail=f"snapshot '{name}-{volume.name}' already exists")
    consistent = g.is_consistent(db.get(GroupType, group.group_type_id))
    guests = _guests(vols) if consistent else []
    gs = GroupSnapshot(name=name, description=description, group_id=group.id, status="creating", project_id=project)
    g.add_named(db, gs, "group snapshot")
    try:
        if not consistent:
            for volume in vols:
                _do_create_snapshot(db, volume.id, names[volume.id], group_snapshot_id=gs.id)
            return gs
        members = []
        for volume in vols:
            _, message = snapshot_record(db, volume.id, names[volume.id], group_snapshot_id=gs.id)
            members.append({**message, "host": volume.host})
    except HTTPException as exc:
        gs.status, gs.error_message = "error", str(exc.detail)
        db.commit()
        raise
    # one worker pauses the guests, takes every snapshot, then resumes them: an LVM node's when there is one
    clients.cast_to_worker("create_group_snapshot", {"group_snapshot_id": gs.id, "members": members, "guests": guests,
                                                     "host": next((m["host"] for m in members if m["host"]), None)})
    return gs


def _guests(vols: list[Volume]) -> list[dict]:
    """The guests to pause for a consistent snapshot of `vols`: the server of each volume in use, once each."""
    guests: dict[str, dict] = {}
    for volume in vols:
        if not volume.attached_to_server_id:
            continue
        if volume.multiattach:
            raise HTTPException(status_code=409, detail=f"volume '{volume.name}' is attached with multi-attach: a consistent "
                                                        "snapshot cannot pause every server that may write to it")
        server = clients.server_placement(volume.attached_to_server_id)
        if not server or not server.get("host") or not server.get("libvirt_domain_name"):
            continue   # gone, or not placed: nothing runs it
        host = None if server["host"] == clients.LEGACY_COMPUTE_HOST else server["host"]
        guests.setdefault(server["libvirt_domain_name"], {"host": host, "libvirt_domain_name": server["libvirt_domain_name"]})
    return list(guests.values())


@router.post("/group-snapshots", status_code=201)
def create_group_snapshot(payload: GroupSnapshotIn,
                          current: Annotated[dict, Depends(policy.require("block-store:group-snapshot:create"))], db: DB):
    gs = take_group_snapshot(db, require_group(db, payload.group, current), payload.name, payload.description)
    return g.group_snapshot_dict(db, gs)


@router.get("/group-snapshots")
def list_group_snapshots(current: CurrentUser, db: DB):
    rows = db.scalars(select(GroupSnapshot).order_by(GroupSnapshot.created_at.desc())).all()
    return {"group_snapshots": [g.group_snapshot_dict(db, r) for r in rows if can_access(r.project_id, current)]}


@router.get("/group-snapshots/{ref}")
def show_group_snapshot(ref: str, current: CurrentUser, db: DB):
    return g.group_snapshot_dict(db, require_group_snapshot(db, ref, current))


def delete_group_snapshot_row(db, gs: GroupSnapshot) -> dict:
    """The group snapshot and the snapshots of its volumes; they become plain snapshots that are being deleted."""
    snaps = g.snapshot_members(db, gs)
    if any(s.status == "creating" for s in snaps):   # a worker is still taking them: it would leave what it makes behind
        raise HTTPException(status_code=409, detail=f"group snapshot '{gs.name}' is creating; delete it when it is done")
    if any((v := db.get(Volume, s.volume_id)) and v.status == "migrating" for s in snaps):
        raise HTTPException(status_code=409, detail="a volume of the group snapshot is migrating; delete it when that is done")
    gs_id = gs.id
    for snap in snaps:
        snap.group_snapshot_id = None
    db.delete(gs)
    db.commit()
    for snap in snaps:
        start_snapshot_delete(db, snap)
    return {"status": "deleted", "id": gs_id}


@router.delete("/group-snapshots/{ref}", status_code=202)
def delete_group_snapshot(ref: str, current: Annotated[dict, Depends(policy.require("block-store:group-snapshot:delete"))],
                          db: DB):
    return delete_group_snapshot_row(db, require_group_snapshot(db, ref, current))
