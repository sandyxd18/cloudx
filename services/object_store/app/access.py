"""Which bucket a caller means, and whether they may read it."""
from fastapi import HTTPException
from shared import policy
from shared.domain import visible_projects
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from .models import Bucket, Grant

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


def find_bucket(db: Session, ref: str, current: dict) -> Bucket | None:
    """The caller's bucket called `ref`, else the one with that id: in its project, or for a domain token in the projects of the domain."""
    ids = _projects(current)
    if not ids:
        return None
    rows = db.query(Bucket).filter(Bucket.name == ref, Bucket.project_id.in_(ids)).limit(2).all()
    if len(rows) > 1:
        raise HTTPException(status_code=409, detail="bucket name is used by several projects of the domain; use a project-scoped token")
    return rows[0] if rows else db.query(Bucket).filter(Bucket.id == ref, Bucket.project_id.in_(ids)).first()


def own_bucket(db: Session, ref: str, current: dict) -> Bucket:
    b = find_bucket(db, ref, current)
    if not b:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    return b


# ── buckets of others ────────────────────────────────────────────────────────

def _granted(current: dict):
    """Which grants are the caller's: those to its project (or the projects of its domain token), and those to the user."""
    return or_(and_(Grant.kind == "project", Grant.grantee.in_(_projects(current))),
               and_(Grant.kind == "user", Grant.grantee == (current.get("sub") or "")))


def shared_buckets(db: Session, current: dict, bucket_id: str | None = None) -> list[tuple[Bucket, list[str]]]:
    """(bucket, what the caller may do) of the buckets that others share with the caller."""
    query = (select(Bucket, Grant.permission).join(Grant, Grant.bucket_id == Bucket.id).where(_granted(current), Bucket.project_id.not_in(_projects(current)))
             .distinct().order_by(Bucket.name, Bucket.id))
    found: dict[str, tuple[Bucket, list[str]]] = {}
    for b, permission in db.execute(query if bucket_id is None else query.where(Bucket.id == bucket_id)):
        found.setdefault(b.id, (b, []))[1].append(permission)
    return [(b, sorted(access)) for b, access in found.values()]


def writable_bucket(db: Session, ref: str, current: dict) -> Bucket:
    """The bucket for a change of its objects: the caller's own, or by its id one that is shared for writing."""
    if b := find_bucket(db, ref, current):
        return b
    for b, access in shared_buckets(db, current, ref):
        if "write" in access:
            return b
        raise HTTPException(status_code=403, detail="the bucket is shared with you for reading only")
    raise HTTPException(status_code=404, detail=NOT_FOUND)


def _public(db: Session, ref: str) -> Bucket | None:
    """By id, else the oldest of that name: a project cannot put its own bucket behind the address of another project's."""
    public = db.query(Bucket).filter(Bucket.visibility == "public-read")
    return public.filter(Bucket.id == ref).first() or public.filter(Bucket.name == ref).order_by(Bucket.created_at).first()


def _any(db: Session, ref: str) -> Bucket | None:
    return db.query(Bucket).filter(Bucket.id == ref).first() or db.query(Bucket).filter(Bucket.name == ref).order_by(Bucket.created_at).first()


def readable_bucket(db: Session, ref: str, current: dict | None, action: str) -> Bucket:
    """The bucket for a read: the caller's own, one that is shared with it (by id), any for an admin, or a public one. `action` is the policy action of the read; a public
    bucket is open to everyone, so it does not apply there."""
    if not current:
        b = _public(db, ref)
        if not b:   # the same answer whether there is a private bucket or none
            raise HTTPException(status_code=401, detail="authentication required: provide X-Auth-Token or access key headers")
        return b
    b = find_bucket(db, ref, current) or next((b for b, access in shared_buckets(db, current, ref) if "read" in access), None)
    if not b and current.get("role") == "admin" and current.get("scope_type") != "domain":
        b = _any(db, ref)
    b = b or _public(db, ref)
    if not b:
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    if b.visibility != "public-read":
        policy.check(action, current)
    return b
