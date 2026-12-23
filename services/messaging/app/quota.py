"""How many queues and how much in messages a project and its domain may have. auth-api keeps the limits."""
import logging
import os
import time

import requests
from fastapi import HTTPException
from shared.domain import check_domain_caps, lock_domain
from shared.internal import internal_headers
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Queue, Subscription, Topic

log = logging.getLogger("messaging-api")

MIB = 1024 ** 2
KEPT = 10   # seconds: auth-api is not asked for every message
_cache: dict[str, tuple[float, dict]] = {}


def limits_of(project_id: str) -> dict:
    """Quota of the project, with the caps of its domain. No limits (logged) when auth-api does not answer, like the other services."""
    hit = _cache.get(project_id)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    url = os.getenv("AUTH_API_URL", "http://auth-api:8000").rstrip("/")
    try:
        r = requests.get(f"{url}/internal/projects/{project_id}/quota", headers=internal_headers(), timeout=5)
        r.raise_for_status()
        limits = r.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("quota check skipped (auth-api): %s", exc)
        limits = {}
    _cache[project_id] = (time.monotonic() + KEPT, limits)
    return limits


def lock(db: Session, project_id: str, limits: dict) -> None:
    """Until the commit nobody else creates, changes or fills a queue of the project (of the domain, if that has caps). Taken before the lock on a queue."""
    lock_domain(db, f"messaging:{project_id}")
    domain = limits.get("domain") or {}
    if domain.get("caps"):
        lock_domain(db, domain.get("domain_id"))


def _count(db: Session, kind, projects: list[str]) -> int:
    return db.scalar(select(func.count()).select_from(kind).where(kind.project_id.in_(projects)))


def used_bytes(db: Session, projects: list[str]) -> int:
    """In queues, and on their way to webhooks."""
    return sum(int(db.scalar(select(func.coalesce(func.sum(size), 0)).where(kind.project_id.in_(projects))))
               for kind, size in ((Queue, Queue.bytes), (Subscription, Subscription.waiting_bytes)))


def check_queues(db: Session, project_id: str, limits: dict) -> None:
    """Room for one more queue or topic; they are counted together."""
    def used(projects):
        return _count(db, Queue, projects) + _count(db, Topic, projects)
    check_domain_caps(db, limits.get("domain"), {"max_queues": (used, 1)})
    if (cap := limits.get("max_queues")) is not None and used([project_id]) >= cap:
        raise HTTPException(413, f"Quota exceeded: max_queues ({cap}) reached")


def check_bytes(db: Session, project_id: str, limits: dict, size: int) -> None:
    domain = limits.get("domain") or {}
    if (cap := (domain.get("caps") or {}).get("max_message_mb")) is not None and used_bytes(db, domain["project_ids"]) + size > cap * MIB:
        raise HTTPException(413, f"Domain quota exceeded: max_message_mb ({cap}) reached")
    if (cap := limits.get("max_message_mb")) is not None and used_bytes(db, [project_id]) + size > cap * MIB:
        raise HTTPException(413, f"Quota exceeded: max_message_mb ({cap}) reached")


def usage(db: Session, project_id: str) -> dict:
    limits = limits_of(project_id)
    mb = limits.get("max_message_mb")
    messages = sum(int(db.scalar(select(func.coalesce(func.sum(number), 0)).where(kind.project_id == project_id)))
                   for kind, number in ((Queue, Queue.message_count), (Subscription, Subscription.waiting)))
    return {"project_id": project_id, "queues": _count(db, Queue, [project_id]), "topics": _count(db, Topic, [project_id]), "max_queues": limits.get("max_queues"), "messages": messages,
            "bytes": used_bytes(db, [project_id]), "max_bytes": None if mb is None else mb * MIB}
