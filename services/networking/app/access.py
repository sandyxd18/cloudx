from fastapi import HTTPException
from shared.domain import can_see as domain_can_see
from shared.domain import visible_projects
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import object_session


def is_admin(current: dict) -> bool:
    return current.get("role") == "admin"


def _is_network(model_or_obj) -> bool:
    return getattr(model_or_obj, "__tablename__", "") == "networking_networks"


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
    if is_admin(current) or pid is None or pid == current.get("project_id") or domain_can_see(current, pid):
        return True
    if _is_network(obj):
        return _network_granted(current, obj)
    return bool(getattr(obj, "shared", False) or getattr(obj, "external", False))


def own(current: dict, obj, label: str):
    """Return obj, or 404 (not 403, so other projects' ids are not revealed)."""
    if not can_see(current, obj):
        raise HTTPException(status_code=404, detail=f"{label} not found")
    return obj


def scope(q, model, current: dict):
    """Restrict a select() to what the caller may see."""
    if is_admin(current):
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
    for flag in ("shared", "external"):
        if hasattr(model, flag):
            cond.append(getattr(model, flag).is_(True))
    return q.where(or_(*cond))


def require_owned(current: dict, db, model, ref: str, label: str):
    from .serializers import require_by_ref

    return own(current, require_by_ref(db, model, ref, label, current=current), label)
