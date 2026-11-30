from fastapi import APIRouter, HTTPException
from shared.auth_middleware import CurrentUser
from sqlalchemy import or_, select

from ..access import is_admin, require_owned
from ..db import DB
from ..models import Network, Port, RbacPolicy
from ..schemas import RbacPolicyIn, RbacPolicyUpdate

router = APIRouter()


def _to_dict(entry: RbacPolicy) -> dict:
    return {"id": entry.id, "object_type": entry.object_type, "object_id": entry.object_id, "action": entry.action,
            "target_project": entry.target_project, "project_id": entry.project_id, "created_at": entry.created_at.isoformat()}


def _visible_entry(current: dict, db, entry_id: str) -> RbacPolicy:
    """The policy for its owner, its target and an admin; 404 for anyone else."""
    entry = db.get(RbacPolicy, entry_id)
    pid = current.get("project_id")
    if not entry or not (is_admin(current) or entry.project_id == pid or entry.target_project in (pid, "*")):
        raise HTTPException(status_code=404, detail="RBAC policy not found")
    return entry


def _owner_only(current: dict, entry: RbacPolicy) -> None:
    if not is_admin(current) and entry.project_id != current.get("project_id"):
        raise HTTPException(status_code=403, detail="only the owner of the network or an admin may change its RBAC policies")


def _still_needed(db, entry: RbacPolicy) -> None:
    """HTTP 409 when taking `entry` away would cut off a project that has ports on the network and has no other grant."""
    if entry.action != "access_as_shared":
        return
    network = db.get(Network, entry.object_id)
    if not network or network.shared:
        return
    ports = select(Port.project_id).where(Port.network_id == network.id, Port.project_id.is_not(None), Port.project_id != network.project_id)
    if entry.target_project != "*":
        ports = ports.where(Port.project_id == entry.target_project)
    for project in set(db.scalars(ports)):
        others = db.scalar(select(RbacPolicy.id).where(
            RbacPolicy.object_type == "network", RbacPolicy.object_id == network.id, RbacPolicy.action == "access_as_shared",
            RbacPolicy.id != entry.id, RbacPolicy.target_project.in_([project, "*"])).limit(1))
        if not others:
            raise HTTPException(status_code=409, detail=f"project {project} still has ports on the network")


def _exists(db, object_id: str, action: str, target: str) -> bool:
    return bool(db.scalar(select(RbacPolicy.id).where(RbacPolicy.object_type == "network", RbacPolicy.object_id == object_id,
                                                      RbacPolicy.action == action, RbacPolicy.target_project == target).limit(1)))


@router.post("/rbac-policies", status_code=201)
def create_rbac_policy(payload: RbacPolicyIn, current: CurrentUser, db: DB):
    network = require_owned(current, db, Network, payload.object_id, "network")
    if not is_admin(current) and network.project_id != current.get("project_id"):
        raise HTTPException(status_code=403, detail="only the owner of the network or an admin may share it")
    if payload.action == "access_as_external" and not network.external:
        raise HTTPException(status_code=400, detail="access_as_external needs an external network")
    if _exists(db, network.id, payload.action, payload.target_project):
        raise HTTPException(status_code=409, detail="the RBAC policy already exists")
    entry = RbacPolicy(object_type="network", object_id=network.id, action=payload.action,
                       target_project=payload.target_project, project_id=network.project_id)
    db.add(entry)
    db.commit()
    db.refresh(entry)
    return _to_dict(entry)


@router.get("/rbac-policies")
def list_rbac_policies(current: CurrentUser, db: DB):
    q = select(RbacPolicy).order_by(RbacPolicy.created_at)
    if not is_admin(current):
        pid = current.get("project_id")
        q = q.where(or_(RbacPolicy.project_id == pid, RbacPolicy.target_project.in_([pid, "*"])))
    return {"rbac_policies": [_to_dict(e) for e in db.scalars(q).all()]}


@router.get("/rbac-policies/{entry_id}")
def show_rbac_policy(entry_id: str, current: CurrentUser, db: DB):
    return _to_dict(_visible_entry(current, db, entry_id))


@router.put("/rbac-policies/{entry_id}")
@router.patch("/rbac-policies/{entry_id}")
def update_rbac_policy(entry_id: str, payload: RbacPolicyUpdate, current: CurrentUser, db: DB):
    entry = _visible_entry(current, db, entry_id)
    _owner_only(current, entry)
    if payload.target_project != entry.target_project:
        if _exists(db, entry.object_id, entry.action, payload.target_project):
            raise HTTPException(status_code=409, detail="the RBAC policy already exists")
        _still_needed(db, entry)
        entry.target_project = payload.target_project
    db.commit()
    return _to_dict(entry)


@router.delete("/rbac-policies/{entry_id}", status_code=204)
def delete_rbac_policy(entry_id: str, current: CurrentUser, db: DB):
    entry = _visible_entry(current, db, entry_id)
    _owner_only(current, entry)
    _still_needed(db, entry)
    db.delete(entry)
    db.commit()
