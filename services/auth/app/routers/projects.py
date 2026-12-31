from fastapi import APIRouter, HTTPException, Query
from shared.auth_middleware import InternalAuth
from sqlalchemy import and_, delete, or_, select
from sqlalchemy.orm import Session

from ..config import ADMIN_PROJECT
from ..db import DB
from ..deps import CurrentUser, UserOrInternal, gate, scope_domain
from ..lookups import _get_project_by_ref, _scoped_project
from ..models import AccessKey, ApplicationCredential, Domain, Group, GroupMember, Project, ProjectPolicyRule, DomainQuota, ProjectQuota, User, utcnow
from ..schemas import ProjectIn, ProjectUpdate, QuotaUpdate
from ..serializers import _project_to_dict

router = APIRouter()


# ── Projects ───────────────────────────────────────────────────────────────────
@router.post("/projects", status_code=201, dependencies=[gate("identity:project:create")])
def create_project(payload: ProjectIn, current: CurrentUser, db: DB):
    scope = scope_domain(current)
    if scope is None:
        domain_id = payload.domain_id or "default"
        if not db.get(Domain, domain_id):
            raise HTTPException(status_code=404, detail="domain not found")
    elif payload.domain_id not in (None, scope):
        raise HTTPException(status_code=403, detail="a domain admin can only create projects in its own domain")
    else:
        domain_id = scope
    if db.scalar(select(Project).where(Project.name == payload.name, Project.domain_id == domain_id)):
        raise HTTPException(status_code=409, detail="project already exists in this domain")
    p = Project(**{**payload.model_dump(), "domain_id": domain_id})
    db.add(p)
    db.commit()
    db.refresh(p)
    return _project_to_dict(p)


@router.get("/projects")
def list_projects(
    current: UserOrInternal, db: DB,
    limit: int = Query(default=100, ge=1, le=1000),
    marker: str | None = None,
):
    if current.get("role") == "admin":
        q = select(Project)
    elif current.get("domain_admin"):
        q = select(Project).where(Project.domain_id == scope_domain(current))
    else:
        user = db.get(User, current["sub"])
        project_ids = set()
        if user and user.project_id:
            project_ids.add(user.project_id)
        group_pids = db.scalars(
            select(Group.project_id)
            .join(GroupMember, Group.id == GroupMember.group_id)
            .where(GroupMember.user_id == current["sub"])
        ).all()
        project_ids.update(group_pids)
        if not project_ids:
            return {"items": []}
        q = select(Project).where(Project.id.in_(project_ids))

    if marker:
        ref = db.get(Project, marker)
        if ref:
            q = q.where(or_(Project.created_at > ref.created_at, and_(Project.created_at == ref.created_at, Project.id > ref.id)))
    q = q.order_by(Project.created_at, Project.id).limit(limit)
    return {"items": [_project_to_dict(p) for p in db.scalars(q).all()]}


@router.get("/projects/{ref}")
def show_project(ref: str, current: CurrentUser, db: DB):
    p = _get_project_by_ref(db, ref, scope_domain(current))
    if current.get("domain_admin") and current.get("role") != "admin":
        return _project_to_dict(_scoped_project(db, ref, current))
    if current.get("role") != "admin":
        user = db.get(User, current["sub"])
        allowed = set()
        if user and user.project_id:
            allowed.add(user.project_id)
        group_pids = db.scalars(
            select(Group.project_id)
            .join(GroupMember, Group.id == GroupMember.group_id)
            .where(GroupMember.user_id == current["sub"])
        ).all()
        allowed.update(group_pids)
        if p.id not in allowed:
            raise HTTPException(status_code=403, detail="forbidden")
    return _project_to_dict(p)


@router.put("/projects/{ref}", dependencies=[gate("identity:project:update")])
def update_project(ref: str, payload: ProjectUpdate, current: CurrentUser, db: DB):
    p = _scoped_project(db, ref, current)
    for k, v in payload.model_dump(exclude_none=True).items():
        setattr(p, k, v)
    db.commit()
    db.refresh(p)
    return _project_to_dict(p)


@router.delete("/projects/{ref}", status_code=204, dependencies=[gate("identity:project:delete")])
def delete_project(ref: str, current: CurrentUser, db: DB):
    p = _scoped_project(db, ref, current)
    if p.name == ADMIN_PROJECT:
        raise HTTPException(status_code=400, detail="cannot delete admin project")
    if db.scalar(select(User.id).where(User.project_id == p.id).limit(1)):
        raise HTTPException(status_code=409, detail="project still has users")
    # Groups, access keys and application credentials scoped to the project go with it.
    group_ids = list(db.scalars(select(Group.id).where(Group.project_id == p.id)))
    if group_ids:
        db.execute(delete(GroupMember).where(GroupMember.group_id.in_(group_ids)))
        db.execute(delete(Group).where(Group.id.in_(group_ids)))
    db.execute(delete(ApplicationCredential).where(ApplicationCredential.project_id == p.id))
    db.execute(delete(AccessKey).where(AccessKey.project_id == p.id))
    db.execute(delete(ProjectPolicyRule).where(ProjectPolicyRule.project_id == p.id))
    db.delete(p)
    db.commit()


def _get_or_create_quota(db: Session, project_id: str) -> ProjectQuota:
    quota = db.get(ProjectQuota, project_id)
    if not quota:
        quota = ProjectQuota(project_id=project_id, max_instances=10, max_vcpus=20, max_ram_mb=32768, max_volume_gb=100)
        db.add(quota)
        db.commit()
        db.refresh(quota)
    return quota


QUOTA_FIELDS = ("max_instances", "max_vcpus", "max_ram_mb", "max_volume_gb", "max_networks", "max_subnets", "max_ports", "max_routers", "max_floating_ips", "max_security_groups", "max_zones", "max_recordsets",
                "max_buckets", "max_object_gb", "max_queues", "max_message_mb", "max_load_balancers",
                "max_shares", "max_share_gb", "max_share_snapshots",
                "max_containers", "max_container_vcpus", "max_container_ram_mb", "max_leases", "max_lease_instances", "max_clusters", "max_databases", "max_scaling_groups")


def _quota_dict(project_id: str, q) -> dict:
    return {"project_id": project_id, **{f: getattr(q, f) for f in QUOTA_FIELDS}}


def domain_caps(db: Session, domain_id: str) -> dict:
    """Aggregate caps of a domain plus the projects they are summed over (empty caps = unlimited)."""
    dq = db.get(DomainQuota, domain_id)
    return {"domain_id": domain_id,
            "project_ids": list(db.scalars(select(Project.id).where(Project.domain_id == domain_id))),
            "caps": {f: getattr(dq, f) for f in QUOTA_FIELDS if dq and getattr(dq, f) is not None}}


@router.get("/internal/projects", dependencies=[InternalAuth])
def internal_project_names(db: DB):
    """id -> name of every project, the oldest first (dns-worker builds <server>.<project>.internal names from it, and of two
    projects whose names come out the same there the older keeps it)."""
    return {"projects": {p.id: p.name for p in db.scalars(select(Project).order_by(Project.created_at, Project.id))}}


@router.get("/internal/projects/{ref}/quota", dependencies=[InternalAuth])
def internal_project_quota(ref: str, db: DB):
    p = _get_project_by_ref(db, ref)
    return {**_quota_dict(p.id, _get_or_create_quota(db, p.id)), "domain": domain_caps(db, p.domain_id)}


@router.get("/projects/{ref}/quota")
def get_project_quota(ref: str, _: UserOrInternal, db: DB):
    p = _get_project_by_ref(db, ref)
    q = _get_or_create_quota(db, p.id)
    return {**_quota_dict(p.id, q), "domain": domain_caps(db, p.domain_id)}


@router.put("/projects/{ref}/quota", dependencies=[gate("identity:project:quota-set")])
def update_project_quota(ref: str, payload: QuotaUpdate, db: DB):
    p = _get_project_by_ref(db, ref)
    q = _get_or_create_quota(db, p.id)
    for k, v in payload.model_dump(exclude_none=True).items():
        setattr(q, k, v)
    q.updated_at = utcnow()
    db.commit()
    db.refresh(q)
    return _quota_dict(p.id, q)
