"""Which bucket a caller means, and whether they may read it."""
from fastapi import HTTPException
from shared import policy
from shared.domain import visible_projects
from sqlalchemy.orm import Session

from .models import Bucket

NOT_FOUND = "bucket not found"


def own_project(current: dict) -> str:
    return current.get("project_id") or current.get("tenant_id") or ""   # "" for a domain token


def _projects(current: dict) -> list[str]:
    """The project of the token, or the projects a domain-scoped token covers (its domain only, also for an admin)."""
    own = own_project(current)
    if own:
        return [own]
    return (visible_projects(current) or []) if current.get("scope_type") == "domain" else []


def buckets_of(db: Session, current: dict) -> list[Bucket]:
    ids = _projects(current)
    return db.query(Bucket).filter(Bucket.project_id.in_(ids)).order_by(Bucket.name, Bucket.created_at).all() if ids else []


def _find(db: Session, ref: str, current: dict) -> Bucket | None:
    """The caller's bucket called `ref`, else the one with that id: in its project, or for a domain token in the projects of the domain."""
    ids = _projects(current)
    if not ids:
        return None
    rows = db.query(Bucket).filter(Bucket.name == ref, Bucket.project_id.in_(ids)).limit(2).all()
    if len(rows) > 1:
        raise HTTPException(status_code=409, detail="bucket name is used by several projects of the domain; use a project-scoped token")
    return rows[0] if rows else db.query(Bucket).filter(Bucket.id == ref, Bucket.project_id.in_(ids)).first()


def own_bucket(db: Session, ref: str, current: dict) -> Bucket:
    b = _find(db, ref, current)
    if not b:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return b


def _public(db: Session, ref: str) -> Bucket | None:
    """By id, else the oldest of that name: a project cannot put its own bucket behind the address of another project's."""
    public = db.query(Bucket).filter(Bucket.visibility == "public-read")
    return public.filter(Bucket.id == ref).first() or public.filter(Bucket.name == ref).order_by(Bucket.created_at).first()


def _any(db: Session, ref: str) -> Bucket | None:
    return db.query(Bucket).filter(Bucket.id == ref).first() or db.query(Bucket).filter(Bucket.name == ref).order_by(Bucket.created_at).first()


def readable_bucket(db: Session, ref: str, current: dict | None, action: str) -> Bucket:
    """The bucket for a read: the caller's own, any for an admin, or a public one. `action` is the policy action of the read; a public
    bucket is open to everyone, so it does not apply there."""
    if not current:
        b = _public(db, ref)
        if not b:   # the same answer whether there is a private bucket or none
            raise HTTPException(status_code=401, detail="authentication required: provide X-Auth-Token or access key headers")
        return b
    b = _find(db, ref, current)
    if not b and current.get("role") == "admin" and current.get("scope_type") != "domain":
        b = _any(db, ref)
    b = b or _public(db, ref)
    if not b:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    if b.visibility != "public-read":
        policy.check(action, current)
    return b
