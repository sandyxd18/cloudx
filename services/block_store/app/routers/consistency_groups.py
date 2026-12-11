"""/consistencygroups and /cgsnapshots: the API from before volume groups, kept for v2 as thin aliases (deprecated, to go
after v2). A consistency group is a volume group of type `consistency`, whose snapshots are taken at one moment; it
allows the types of the volumes put into it. The answers keep their old shape (`volume_ids`, `consistency_group_id`)."""
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from shared import policy
from shared.auth_middleware import CurrentUser
from sqlalchemy import select

from .. import groups as g
from ..config import log
from ..db import DB
from ..lookups import can_access, name_taken, require_group, require_group_snapshot, require_group_type, require_volume
from ..models import GroupSnapshot, VolumeGroup, VolumeType
from ..schemas import CGSnapshotIn, ConsistencyGroupIn
from ..serializers import _fmt_ts
from .groups import delete_group_row, delete_group_snapshot_row, take_group_snapshot

router = APIRouter()

CG, CGS = "Consistency group", "CG snapshot"   # the 404s of the API before groups


def _cg_to_dict(db, group: VolumeGroup) -> dict:
    g.settle_group(db, group)
    return {"id": group.id, "name": group.name, "description": group.description, "status": group.status,
            "project_id": group.project_id, "volume_ids": [v.id for v in g.members(db, group)],
            "created_at": _fmt_ts(group.created_at)}


def _cgs_to_dict(db, gs: GroupSnapshot) -> dict:
    g.settle_group_snapshot(db, gs)
    return {"id": gs.id, "name": gs.name, "description": gs.description, "consistency_group_id": gs.group_id,
            "status": gs.status, "project_id": gs.project_id, "created_at": _fmt_ts(gs.created_at)}


@router.post("/consistencygroups", status_code=201)
def create_consistency_group(payload: ConsistencyGroupIn,
                             current: Annotated[dict, Depends(policy.require("block-store:group:create"))], db: DB):
    """A group of type `consistency`, optionally with volumes; it allows their types (all types when it has none)."""
    project = current.get("project_id")
    g.check_groups_quota(db, project)
    if name_taken(db, VolumeGroup, payload.name, project):
        raise HTTPException(status_code=409, detail="consistency group already exists")
    vols = [require_volume(db, ref, current) for ref in payload.volume_ids]
    types = sorted({v.volume_type for v in vols if v.volume_type}) or list(db.scalars(select(VolumeType.name)).all())
    group = VolumeGroup(name=payload.name, description=payload.description, status="available", project_id=project,
                        group_type_id=require_group_type(db, "consistency").id, volume_types=json.dumps(types))
    joining = g.joining(db, group, payload.volume_ids, current, widen=True)
    g.add_named(db, group, "consistency group")
    for volume in joining:
        volume.group_id = group.id
    db.commit()
    log.info("consistency group %s created with %d volumes", group.id, len(joining))
    return _cg_to_dict(db, group)


@router.get("/consistencygroups")
def list_consistency_groups(current: CurrentUser, db: DB):
    rows = db.scalars(select(VolumeGroup).order_by(VolumeGroup.created_at.desc())).all()
    return {"consistencygroups": [_cg_to_dict(db, r) for r in rows if can_access(r.project_id, current)]}


@router.get("/consistencygroups/{ref}")
def get_consistency_group(ref: str, current: CurrentUser, db: DB):
    return _cg_to_dict(db, require_group(db, ref, current, CG))


@router.post("/consistencygroups/{ref}/action")
def consistency_group_action(ref: str, payload: dict, current: Annotated[dict, Depends(policy.require("block-store:group:update"))],
                             db: DB):
    """{"add_volumes": {"volumes": [...]}}, {"remove_volumes": {"volumes": [...]}} or {"delete": {}} (refused while the
    group has volumes)."""
    group = require_group(db, ref, current, CG)
    if "add_volumes" in payload:
        g.add_volumes(db, group, (payload["add_volumes"] or {}).get("volumes", []), current, widen=True)
    elif "remove_volumes" in payload:
        g.remove_volumes(db, group, (payload["remove_volumes"] or {}).get("volumes", []), current)
    elif "delete" in payload:
        return delete_group_row(db, group, delete_volumes=False)
    else:
        raise HTTPException(status_code=400, detail=f"Unknown action: {list(payload.keys())}")
    return _cg_to_dict(db, group)


@router.delete("/consistencygroups/{ref}", status_code=202)
def delete_consistency_group(ref: str, current: Annotated[dict, Depends(policy.require("block-store:group:delete"))], db: DB):
    return delete_group_row(db, require_group(db, ref, current, CG), delete_volumes=False)


@router.post("/cgsnapshots", status_code=201)
def create_cgsnapshot(payload: CGSnapshotIn, current: Annotated[dict, Depends(policy.require("block-store:group-snapshot:create"))],
                      db: DB):
    group = require_group(db, payload.consistency_group_id, current, CG)
    return _cgs_to_dict(db, take_group_snapshot(db, group, payload.name, payload.description))


@router.get("/cgsnapshots")
def list_cgsnapshots(current: CurrentUser, db: DB):
    rows = db.scalars(select(GroupSnapshot).order_by(GroupSnapshot.created_at.desc())).all()
    return {"cgsnapshots": [_cgs_to_dict(db, r) for r in rows if can_access(r.project_id, current)]}


@router.get("/cgsnapshots/{ref}")
def get_cgsnapshot(ref: str, current: CurrentUser, db: DB):
    return _cgs_to_dict(db, require_group_snapshot(db, ref, current, CGS))


@router.delete("/cgsnapshots/{ref}", status_code=202)
def delete_cgsnapshot(ref: str, current: Annotated[dict, Depends(policy.require("block-store:group-snapshot:delete"))], db: DB):
    return delete_group_snapshot_row(db, require_group_snapshot(db, ref, current, CGS))
