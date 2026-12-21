from fastapi import APIRouter, HTTPException
from shared.auth_middleware import CurrentUser
from sqlalchemy import or_, select

from ..access import is_admin, require_owned
from ..db import DB
from ..models import AddressScope, FloatingIP, Network, Port, QosPolicy, RbacPolicy, Router, SecurityGroup, Subnet, SubnetPool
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


# object_type -> (model, label, how the object is used: (model, column of the reference) pairs whose project_id is the user);
# the groups of a port are a list of ids in one text column
def _kinds() -> dict:
    return {
        "network": (Network, "network", ((Port, Port.network_id),)),
        "qos_policy": (QosPolicy, "QoS policy", ((Port, Port.qos_policy_id), (Network, Network.qos_policy_id),
                                                 (FloatingIP, FloatingIP.qos_policy_id), (Router, Router.qos_policy_id))),
        "subnetpool": (SubnetPool, "subnet pool", ((Subnet, Subnet.subnetpool_id),)),
        "address_scope": (AddressScope, "address scope", ((SubnetPool, SubnetPool.address_scope_id),)),
        "security_group": (SecurityGroup, "security group", ((Port, Port.security_group_ids),)),
    }


def _owner_only(current: dict, entry: RbacPolicy) -> None:
    if not is_admin(current) and entry.project_id != current.get("project_id"):
        label = _kinds()[entry.object_type][1]
        raise HTTPException(status_code=403, detail=f"only the owner of the {label} or an admin may change its RBAC policies")


def _still_needed(db, entry: RbacPolicy) -> None:
    """HTTP 409 when taking `entry` away would cut off a project that uses the object and has no other grant."""
    if entry.action != "access_as_shared":
        return
    model, label, usages = _kinds()[entry.object_type]
    obj = db.get(model, entry.object_id)
    if not obj or getattr(obj, "shared", False):
        return
    projects = set()
    for user_model, column in usages:
        refers = column.contains(obj.id) if entry.object_type == "security_group" else column == obj.id
        used = select(user_model.project_id).where(refers, user_model.project_id.is_not(None), user_model.project_id != obj.project_id)
        if entry.target_project != "*":
            used = used.where(user_model.project_id == entry.target_project)
        projects.update(db.scalars(used))
    for project in sorted(projects):
        others = db.scalar(select(RbacPolicy.id).where(
            RbacPolicy.object_type == entry.object_type, RbacPolicy.object_id == obj.id, RbacPolicy.action == "access_as_shared",
            RbacPolicy.id != entry.id, RbacPolicy.target_project.in_([project, "*"])).limit(1))
        if not others:
            what = "ports on the network" if entry.object_type == "network" else f"resources that use the {label}"
            raise HTTPException(status_code=409, detail=f"project {project} still has {what}")


def _exists(db, object_type: str, object_id: str, action: str, target: str) -> bool:
    return bool(db.scalar(select(RbacPolicy.id).where(RbacPolicy.object_type == object_type, RbacPolicy.object_id == object_id,
                                                      RbacPolicy.action == action, RbacPolicy.target_project == target).limit(1)))


@router.post("/rbac-policies", status_code=201)
def create_rbac_policy(payload: RbacPolicyIn, current: CurrentUser, db: DB):
    model, label, _ = _kinds()[payload.object_type]
    obj = require_owned(current, db, model, payload.object_id, label)
    if not is_admin(current) and obj.project_id != current.get("project_id"):
        raise HTTPException(status_code=403, detail=f"only the owner of the {label} or an admin may share it")
    if payload.action == "access_as_external" and payload.object_type != "network":
        raise HTTPException(status_code=400, detail="access_as_external is for a network; use access_as_shared")
    if payload.action == "access_as_external" and not obj.external:
        raise HTTPException(status_code=400, detail="access_as_external needs an external network")
    if _exists(db, payload.object_type, obj.id, payload.action, payload.target_project):
        raise HTTPException(status_code=409, detail="the RBAC policy already exists")
    entry = RbacPolicy(object_type=payload.object_type, object_id=obj.id, action=payload.action,
                       target_project=payload.target_project, project_id=obj.project_id)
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
        if _exists(db, entry.object_type, entry.object_id, entry.action, payload.target_project):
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
