"""How many load balancers a project and its domain may have (auth-api keeps the limits), and how much fits in one."""
import logging
import os

import requests
from fastapi import HTTPException
from shared.domain import check_domain_caps, lock_domain
from shared.internal import internal_headers
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import LoadBalancer

log = logging.getLogger("load-balancer-api")
LISTENERS, POOLS, MEMBERS = 50, 50, 200   # of a load balancer, of a load balancer, of a pool


def limits_of(project_id: str) -> dict:
    """No limits (logged) when auth-api does not answer, like the other services."""
    url = os.getenv("AUTH_API_URL", "http://auth-api:8000").rstrip("/")
    try:
        r = requests.get(f"{url}/internal/projects/{project_id}/quota", headers=internal_headers(), timeout=5)
        r.raise_for_status()
        return r.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("quota check skipped (auth-api): %s", exc)
        return {}


def check_load_balancers(db: Session, project_id: str) -> None:
    """Room for one more. Until the commit nobody else makes one in the project."""
    limits = limits_of(project_id)
    lock_domain(db, f"load-balancer:{project_id}")

    def used(projects: list[str]) -> int:
        return db.scalar(select(func.count()).select_from(LoadBalancer).where(LoadBalancer.project_id.in_(projects)))
    check_domain_caps(db, limits.get("domain"), {"max_load_balancers": (used, 1)})
    if (cap := limits.get("max_load_balancers")) is not None and used([project_id]) >= cap:
        raise HTTPException(413, f"Quota exceeded: max_load_balancers ({cap}) reached")


def check_room(have: int, more: int, limit: int, what: str) -> None:
    if have + more > limit:
        raise HTTPException(413, f"at most {limit} {what}")
