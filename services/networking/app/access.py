from fastapi import HTTPException
from shared.domain import can_see as domain_can_see
from shared.domain import owns, sees_all, visible_projects
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import object_session


def is_admin(current: dict) -> bool:
    return current.get("role") == "admin"


def _is_network(model_or_obj) -> bool:
    return getattr(model_or_obj, "__tablename__", "") == "networking_networks"


# Objects other than networks that an RBAC entry (action access_as_shared) can open to other projects: table -> object_type.
RBAC_OBJECT_TYPES = {
    "networking_qos_policies": "qos_policy",
    "networking_subnet_pools": "subnetpool",
    "networking_address_scopes": "address_scope",
    "networking_security_groups": "security_group",
}


def rbac_type(model_or_obj) -> str | None:
    """The RbacPolicy object_type of a model or object that can be shared by an entry, None for the others."""
    return RBAC_OBJECT_TYPES.get(getattr(model_or_obj, "__tablename__", ""))


def _object_granted(current: dict, obj, object_type: str) -> bool:
    """An object of another project: visible when it is shared (flag) or an access_as_shared entry names the caller's project or "*"."""
    if getattr(obj, "shared", False):
        return True
    from .models import RbacPolicy

    session = object_session(obj)
    if not session:
        return False
    return bool(session.scalar(select(RbacPolicy.id).where(
        RbacPolicy.object_type == object_type, RbacPolicy.object_id == obj.id, RbacPolicy.action == "access_as_shared",
        RbacPolicy.target_project.in_([current.get("project_id"), "*"])).limit(1)))


def _network_granted(current: dict, network) -> bool:
    """A network of another project: visible when it is shared (flag or RBAC entry for the caller's project or "*"), or
    external and not narrowed by `access_as_external` entries."""
    if network.shared:
        return True
    from .models import RbacPolicy

    session = object_session(network)
    rows = list(session.scalars(select(RbacPolicy).where(RbacPolicy.object_type == "network", RbacPolicy.object_id == network.id))) if session else []
    mine = {current.get("project_id"), "*"}
    if any(r.target_project in mine for r in rows):
        return network.external or any(r.action == "access_as_shared" for r in rows if r.target_project in mine)
    if network.external:
        return not any(r.action == "access_as_external" for r in rows)  # no entry narrows it: open to all, as before
    return False


def can_see(current: dict, obj) -> bool:
    # project_id NULL = created before ownership existed or a global default; visible to everyone
    pid = getattr(obj, "project_id", None)
    if sees_all(current) or pid is None or pid == current.get("project_id") or domain_can_see(current, pid):
        return True
    if _is_network(obj):
        return _network_granted(current, obj)
    if rbac_type(obj):
        return _object_granted(current, obj, rbac_type(obj))
    return bool(getattr(obj, "shared", False) or getattr(obj, "external", False))


def own(current: dict, obj, label: str):
    """Return obj, or 404 (not 403, so other projects' ids are not revealed)."""
    if not can_see(current, obj):
        raise HTTPException(status_code=404, detail=f"{label} not found")
    return obj


def scope(q, model, current: dict):
    """Restrict a select() to what the caller may see."""
    if sees_all(current):   # an admin, unless its token is domain-scoped
        return q
    cond = [model.project_id.is_(None), model.project_id.in_(visible_projects(current) or [current.get("project_id")])]
    if _is_network(model):
        from .models import RbacPolicy

        mine = [current.get("project_id"), "*"]
        entries = select(RbacPolicy.object_id).where(RbacPolicy.object_type == "network")
        cond.append(model.shared.is_(True))
        cond.append(model.id.in_(entries.where(RbacPolicy.target_project.in_(mine))))
        # an external network is open to everyone unless an access_as_external entry narrows it
        cond.append(and_(model.external.is_(True), model.id.not_in(entries.where(RbacPolicy.action == "access_as_external"))))
        return q.where(or_(*cond))
    if rbac_type(model):
        from .models import RbacPolicy

        if hasattr(model, "shared"):   # a security group has no such flag
            cond.append(model.shared.is_(True))
        cond.append(model.id.in_(select(RbacPolicy.object_id).where(
            RbacPolicy.object_type == rbac_type(model), RbacPolicy.action == "access_as_shared",
            RbacPolicy.target_project.in_([current.get("project_id"), "*"]))))
        return q.where(or_(*cond))
    for flag in ("shared", "external"):
        if hasattr(model, flag):
            cond.append(getattr(model, flag).is_(True))
    return q.where(or_(*cond))


def require_owned(current: dict, db, model, ref: str, label: str):
    from .serializers import require_by_ref

    return own(current, require_by_ref(db, model, ref, label, current=current), label)


def require_changeable(current: dict, db, model, ref: str, label: str):
    """require_owned, for a change: an object the caller only sees (shared, external, or without an owner) is a 403."""
    obj = require_owned(current, db, model, ref, label)
    if not owns(current, obj.project_id):
        raise HTTPException(status_code=403, detail=f"the {label} belongs to another project")
    return obj
