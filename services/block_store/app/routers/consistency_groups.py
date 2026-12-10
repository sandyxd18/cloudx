from typing import Annotated
import json

from fastapi import APIRouter, Depends, HTTPException
from shared import policy
from shared.auth_middleware import CurrentUser
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .. import clients
from ..config import log
from ..db import DB
from ..lookups import can_access, require_cg, require_volume
from ..models import CGSnapshot, ConsistencyGroup, Snapshot, Volume
from ..schemas import CGSnapshotIn, ConsistencyGroupIn
from ..service import refuse_if_migrating, snapshot_server, start_snapshot_delete
from ..serializers import _fmt_ts

router = APIRouter()


# ── Consistency Groups ────────────────────────────────────────────────────────
# A consistency group is a set of volumes whose snapshots are captured
# atomically (or as close to atomically as the backend allows).
# Reference: Block storage consistency groups specification

def _cg_to_dict(cg: ConsistencyGroup) -> dict:
    return {
        "id":          cg.id,
        "name":        cg.name,
        "description": cg.description,
        "status":      cg.status,
        "project_id":  cg.project_id,
        "volume_ids":  json.loads(cg.volume_ids or "[]"),
        "created_at":  _fmt_ts(cg.created_at),
    }


def _cgs_to_dict(cgs: CGSnapshot) -> dict:
    return {
        "id":                   cgs.id,
        "name":                 cgs.name,
        "description":          cgs.description,
        "consistency_group_id": cgs.consistency_group_id,
        "status":               cgs.status,
        "project_id":           cgs.project_id,
        "created_at":           _fmt_ts(cgs.created_at),
    }


def _add_named(db, row, what: str) -> None:
    """Write a new group or group snapshot. Its name is unique, across projects too: one already in use is a 409."""
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail=f"{what} already exists") from None
    db.refresh(row)


@router.post("/consistencygroups", status_code=201)
def create_consistency_group(payload: ConsistencyGroupIn, current: Annotated[dict, Depends(policy.require("block-store:consistency-group:create"))], db: DB):
    """Create a new consistency group optionally pre-populated with volumes."""
    # Every volume must exist and belong to the caller's project before the group is written
    volume_ids = [require_volume(db, vid, current).id for vid in payload.volume_ids]

    cg = ConsistencyGroup(
        name=payload.name,
        description=payload.description,
        status="available",
        project_id=current.get("project_id"),
        volume_ids=json.dumps(volume_ids),
    )
    _add_named(db, cg, "consistency group")
    log.info("ConsistencyGroup %s created with %d volumes", cg.id, len(volume_ids))
    return _cg_to_dict(cg)


@router.get("/consistencygroups")
def list_consistency_groups(current: CurrentUser, db: DB):
    """List all consistency groups for the current project."""
    project_id = current.get("project_id")
    q = select(ConsistencyGroup)
    if current.get("role") != "admin":
        q = q.where(ConsistencyGroup.project_id == project_id)
    cgs = db.scalars(q.order_by(ConsistencyGroup.created_at.desc())).all()
    return {"consistencygroups": [_cg_to_dict(cg) for cg in cgs]}


@router.get("/consistencygroups/{ref}")
def get_consistency_group(ref: str, current: CurrentUser, db: DB):
    return _cg_to_dict(require_cg(db, ref, current))


@router.post("/consistencygroups/{ref}/action")
def consistency_group_action(ref: str, payload: dict, current: CurrentUser, db: DB):
    """
    Perform an action on a consistency group.

    Supported actions:
    - add_volumes: {"add_volumes": {"volumes": ["vol_id_1", "vol_id_2"]}}
    - remove_volumes: {"remove_volumes": {"volumes": ["vol_id_1"]}}
    - delete: {"delete": {}}
    """
    cg = require_cg(db, ref, current)

    if "add_volumes" in payload:
        current_ids = set(json.loads(cg.volume_ids or "[]"))
        new_ids = payload["add_volumes"].get("volumes", [])
        resolved = [require_volume(db, vid, current).id for vid in new_ids]  # validate all, then write
        current_ids.update(resolved)
        cg.volume_ids = json.dumps(list(current_ids))
        db.commit()
        db.refresh(cg)
        return _cg_to_dict(cg)

    elif "remove_volumes" in payload:
        current_ids = set(json.loads(cg.volume_ids or "[]"))
        remove_ids = set()
        for vid in payload["remove_volumes"].get("volumes", []):
            remove_ids.add(vid)
            vol = db.get(Volume, vid) or db.scalar(select(Volume).where(Volume.name == vid))
            if vol:  # a group stores ids: a name removes the volume it names
                remove_ids.add(vol.id)
        cg.volume_ids = json.dumps(list(current_ids - remove_ids))
        db.commit()
        db.refresh(cg)
        return _cg_to_dict(cg)

    elif "delete" in payload:
        db.delete(cg)
        db.commit()
        return {"status": "deleted", "id": cg.id}

    else:
        raise HTTPException(status_code=400, detail=f"Unknown action: {list(payload.keys())}")


@router.delete("/consistencygroups/{ref}", status_code=202)
def delete_consistency_group(ref: str, current: Annotated[dict, Depends(policy.require("block-store:consistency-group:delete"))], db: DB):
    """Delete a consistency group (does NOT delete the volumes inside it)."""
    cg = require_cg(db, ref, current)
    db.delete(cg)
    db.commit()
    return {"status": "deleted", "id": cg.id}


# ── CG Snapshots ──────────────────────────────────────────────────────────────

@router.post("/cgsnapshots", status_code=201)
def create_cgsnapshot(payload: CGSnapshotIn, current: CurrentUser, db: DB):
    """
    Create an atomic snapshot of all volumes in a consistency group.

    For Ceph backends: uses rbd group snapshot (atomic).
    For LVM backends: snapshots volumes sequentially (best-effort).
    """
    cg = require_cg(db, payload.consistency_group_id, current)
    volume_ids = json.loads(cg.volume_ids or "[]")
    if not volume_ids:
        raise HTTPException(status_code=400, detail="Consistency group has no volumes")
    members = db.scalars(select(Volume).where(Volume.id.in_(volume_ids))).all()
    if not all(can_access(v.project_id, current) for v in members):
        raise HTTPException(status_code=409, detail="consistency group has volumes outside your project")
    hosts = {v.host for v in members}
    if len(hosts) > 1:
        raise HTTPException(status_code=409, detail="consistency group volumes live on different storage nodes")
    for member in members:
        refuse_if_migrating(member)
    servers = {member.id: snapshot_server(member) for member in members}

    cgs = CGSnapshot(
        name=payload.name,
        description=payload.description,
        consistency_group_id=cg.id,
        status="creating",
        project_id=cg.project_id or current.get("project_id"),  # the snapshot follows its group's project
    )
    _add_named(db, cgs, "group snapshot")

    # Gather volume info for each member volume
    volumes_info = []
    for vid in volume_ids:
        vol = db.scalar(select(Volume).where(Volume.id == vid))
        if vol:
            volumes_info.append({
                "volume_id": vol.id,
                "name":      vol.name,
                "path":      vol.path,
                "backend":   vol.backend,
                "size_gb":   vol.size_gb,
                **({"server": servers[vol.id]} if servers.get(vol.id) else {}),
            })

    # Dispatch async to worker — sequential loop snapshot
    clients.cast_to_worker("create_cgsnapshot", {
        "cgsnapshot_id":      cgs.id,
        "consistency_group_id": cg.id,
        "volumes":            volumes_info,
        "host":               next(iter(hosts), None),
    })
    log.info("CGSnapshot %s dispatched for group %s (%d volumes)", cgs.id, cg.id, len(volumes_info))
    return _cgs_to_dict(cgs)


@router.get("/cgsnapshots")
def list_cgsnapshots(current: CurrentUser, db: DB):
    """List all CG snapshots for the current project."""
    project_id = current.get("project_id")
    q = select(CGSnapshot)
    if current.get("role") != "admin":
        q = q.where(CGSnapshot.project_id == project_id)
    snaps = db.scalars(q.order_by(CGSnapshot.created_at.desc())).all()
    return {"cgsnapshots": [_cgs_to_dict(s) for s in snaps]}


@router.get("/cgsnapshots/{ref}")
def get_cgsnapshot(ref: str, current: CurrentUser, db: DB):
    snap = db.scalar(select(CGSnapshot).where(
        (CGSnapshot.id == ref) | (CGSnapshot.name == ref)
    ))
    if not snap or not can_access(snap.project_id, current):
        raise HTTPException(status_code=404, detail=f"CG snapshot '{ref}' not found")
    return _cgs_to_dict(snap)


@router.delete("/cgsnapshots/{ref}", status_code=202)
def delete_cgsnapshot(ref: str, current: CurrentUser, db: DB):
    """Delete a group snapshot and the snapshots of its volumes."""
    snap = db.scalar(select(CGSnapshot).where(
        (CGSnapshot.id == ref) | (CGSnapshot.name == ref)
    ))
    if not snap or not can_access(snap.project_id, current):
        raise HTTPException(status_code=404, detail=f"CG snapshot '{ref}' not found")
    # the worker named the record of each member after the group snapshot and the volume
    members = db.scalars(select(Snapshot).where(Snapshot.id.startswith(f"{snap.id}-", autoescape=True))).all()
    if any((v := db.get(Volume, m.volume_id)) and v.status == "migrating" for m in members):
        raise HTTPException(status_code=409, detail="a volume of the group snapshot is migrating; delete it when that is done")
    snap_id = snap.id
    db.delete(snap)
    db.commit()
    for member in members:
        start_snapshot_delete(db, member)
    return {"status": "deleted", "id": snap_id}
