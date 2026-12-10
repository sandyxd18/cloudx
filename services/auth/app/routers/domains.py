from fastapi import APIRouter, HTTPException
from sqlalchemy import select

from ..db import DB
from shared.auth_middleware import InternalAuth
from ..deps import CurrentUser, gate, scope_domain
from ..models import Domain, DomainQuota, Project, User, utcnow
from ..schemas import DomainIn, DomainQuotaUpdate, DomainUpdate
from .projects import QUOTA_FIELDS, domain_caps

router = APIRouter()


def _domain_to_dict(d: Domain) -> dict:
    return {
        "id": d.id,
        "name": d.name,
        "description": d.description,
        "enabled": d.enabled,
        "mfa_required": bool(d.mfa_required),
        "created_at": d.created_at.isoformat(),
    }


@router.post("/v3/domains", status_code=201, dependencies=[gate("identity:domain:create")])
def create_domain(payload: DomainIn, db: DB):
    """Create a new domain (admin only)."""
    if db.scalar(select(Domain).where(Domain.name == payload.name)):
        raise HTTPException(status_code=409, detail="domain already exists")
    domain = Domain(**payload.model_dump())
    db.add(domain)
    db.commit()
    db.refresh(domain)
    return _domain_to_dict(domain)


@router.get("/v3/domains", dependencies=[gate("identity:domain:list")])
def list_domains(current: CurrentUser, db: DB):
    """List all domains (a domain admin sees only its own)."""
    q = select(Domain).order_by(Domain.name)
    if scope_domain(current) is not None:
        q = q.where(Domain.id == scope_domain(current))
    domains = db.scalars(q).all()
    return {"domains": [_domain_to_dict(d) for d in domains]}


@router.get("/v3/domains/{domain_id}", dependencies=[gate("identity:domain:show")])
def show_domain(domain_id: str, current: CurrentUser, db: DB):
    """Get a specific domain by ID or name."""
    domain = db.get(Domain, domain_id)
    if not domain:
        domain = db.scalar(select(Domain).where(Domain.name == domain_id))
    if not domain or scope_domain(current) not in (None, domain.id):
        raise HTTPException(status_code=404, detail="domain not found")
    return _domain_to_dict(domain)


@router.patch("/v3/domains/{domain_id}", dependencies=[gate("identity:domain:update")])
def update_domain(domain_id: str, payload: DomainUpdate, db: DB):
    """Update domain properties (admin only)."""
    domain = db.get(Domain, domain_id)
    if not domain:
        raise HTTPException(status_code=404, detail="domain not found")
    if domain.id == "default" and payload.enabled is False:
        raise HTTPException(status_code=403, detail="cannot disable the default domain")
    for field, value in payload.model_dump(exclude_none=True).items():
        setattr(domain, field, value)
    db.commit()
    db.refresh(domain)
    return _domain_to_dict(domain)


@router.delete("/v3/domains/{domain_id}", status_code=204, dependencies=[gate("identity:domain:delete")])
def delete_domain(domain_id: str, db: DB):
    """Delete a domain (admin only). Cannot delete the default domain."""
    if domain_id == "default":
        raise HTTPException(status_code=403, detail="cannot delete the default domain")
    domain = db.get(Domain, domain_id)
    if not domain:
        raise HTTPException(status_code=404, detail="domain not found")
    if db.scalar(select(Project.id).where(Project.domain_id == domain.id).limit(1)) or \
            db.scalar(select(User.id).where(User.domain_id == domain.id).limit(1)):
        raise HTTPException(status_code=409, detail="domain still has projects or users")
    db.delete(domain)
    db.commit()


def _quota_view(db, domain_id: str) -> dict:
    caps = domain_caps(db, domain_id)
    return {"domain_id": domain_id, **{f: caps["caps"].get(f) for f in QUOTA_FIELDS}}


@router.get("/v3/domains/{domain_id}/quota", dependencies=[gate("identity:domain:quota-show")])
def get_domain_quota(domain_id: str, current: CurrentUser, db: DB):
    """Aggregate caps (null = unlimited). A domain admin reads its own domain only."""
    if not db.get(Domain, domain_id) or scope_domain(current) not in (None, domain_id):
        raise HTTPException(status_code=404, detail="domain not found")
    return _quota_view(db, domain_id)


@router.put("/v3/domains/{domain_id}/quota", dependencies=[gate("identity:domain:quota-set")])
def set_domain_quota(domain_id: str, payload: DomainQuotaUpdate, db: DB):
    """Cap the sum over all projects of the domain; DELETE lifts every cap."""
    if not db.get(Domain, domain_id):
        raise HTTPException(status_code=404, detail="domain not found")
    dq = db.get(DomainQuota, domain_id) or DomainQuota(domain_id=domain_id)
    for k, v in payload.model_dump(exclude_none=True).items():
        setattr(dq, k, v)
    dq.updated_at = utcnow()
    db.add(dq)
    db.commit()
    return _quota_view(db, domain_id)


@router.delete("/v3/domains/{domain_id}/quota", status_code=204, dependencies=[gate("identity:domain:quota-clear")])
def clear_domain_quota(domain_id: str, db: DB):
    dq = db.get(DomainQuota, domain_id)
    if dq:
        db.delete(dq)
        db.commit()


@router.get("/internal/domains/{domain_id}/projects", dependencies=[InternalAuth])
def internal_domain_projects(domain_id: str, db: DB):
    return domain_caps(db, domain_id)
