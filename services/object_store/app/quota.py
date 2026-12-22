"""How much fits: the limits of a bucket, and those of its project and domain, which auth-api keeps.

Everything that takes space counts: objects, old versions and the parts of unfinished uploads. A change that adds nothing always passes, also
when a limit was set below what is there."""
import logging
import os

import requests
from fastapi import HTTPException
from shared.domain import check_domain_caps, lock_domain
from shared.internal import internal_headers
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Bucket

log = logging.getLogger("object-store-api")

GIB = 1024 ** 3


def limits_of(project_id: str) -> dict:
    """Quota of the project, with the caps of its domain. ponytail: no limits (logged) when auth-api does not answer, like the other services."""
    url = os.getenv("AUTH_API_URL", "http://auth-api:8000").rstrip("/")
    try:
        r = requests.get(f"{url}/internal/projects/{project_id}/quota", headers=internal_headers(), timeout=5)
        r.raise_for_status()
        return r.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("quota check skipped (auth-api): %s", exc)
        return {}


def counters(b: Bucket) -> tuple[int, int]:
    return b.size_bytes + b.other_bytes, b.object_count


def used_bytes(db: Session, projects: list[str]) -> int:
    return int(db.scalar(select(func.coalesce(func.sum(Bucket.size_bytes + Bucket.other_bytes), 0)).where(Bucket.project_id.in_(projects))))


def _left(db: Session, b: Bucket, limits: dict) -> tuple[int, str] | None:
    """The bytes that still fit (negative: too many are there) and the limit that is nearest; None without any limit."""
    left = []
    if b.max_bytes is not None:
        left.append((b.max_bytes - counters(b)[0], f"Quota exceeded: max_bytes of the bucket ({b.max_bytes}) reached"))
    if (cap := limits.get("max_object_gb")) is not None:
        left.append((cap * GIB - used_bytes(db, [b.project_id]), f"Quota exceeded: max_object_gb ({cap}) reached"))
    domain = limits.get("domain") or {}
    if (cap := (domain.get("caps") or {}).get("max_object_gb")) is not None:
        left.append((cap * GIB - used_bytes(db, domain["project_ids"]), f"Domain quota exceeded: max_object_gb ({cap}) reached"))
    return min(left) if left else None


def _lock(db: Session, project_id: str, limits: dict) -> None:
    """Until the commit no other bucket of the project (and of the domain, if that has caps) grows. Taken after the lock on the bucket."""
    lock_domain(db, f"object-store:{project_id}")
    domain = limits.get("domain") or {}
    if domain.get("caps"):
        lock_domain(db, domain.get("domain_id"))


def room(db: Session, b: Bucket, limits: dict, freed: int) -> tuple[int, str] | None:
    """The largest content that would be taken now, when it frees `freed` bytes, and the message for a larger one; None without any limit."""
    left = _left(db, b, limits)
    return left and (freed + max(0, left[0]), left[1])


def too_many(b: Bucket) -> str:
    return f"Quota exceeded: max_objects of the bucket ({b.max_objects}) reached"


def check_count(b: Bucket, before: int) -> None:
    if b.max_objects is not None and b.object_count > max(before, b.max_objects):
        raise HTTPException(status_code=413, detail=too_many(b))


def check_growth(db: Session, b: Bucket, limits: dict, before: tuple[int, int]) -> None:
    """413 when this transaction, which has the lock on the bucket and has changed its counters from `before`, goes over a limit."""
    check_count(b, before[1])
    if counters(b)[0] <= before[0]:
        return
    db.flush()
    _lock(db, b.project_id, limits)
    left = _left(db, b, limits)
    if left and left[0] < 0:
        raise HTTPException(status_code=413, detail=left[1])


def check_buckets(db: Session, project_id: str, limits: dict) -> None:
    """413 when the project or its domain may not have one bucket more."""
    def used(projects):
        return db.scalar(select(func.count()).select_from(Bucket).where(Bucket.project_id.in_(projects)))
    _lock(db, project_id, limits)
    check_domain_caps(db, limits.get("domain"), {"max_buckets": (used, 1)})
    if (cap := limits.get("max_buckets")) is not None and used([project_id]) >= cap:
        raise HTTPException(status_code=413, detail=f"Quota exceeded: max_buckets ({cap}) reached")
