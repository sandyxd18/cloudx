import os

import requests
from fastapi import HTTPException
from shared.domain import check_domain_caps, lock_domain
from shared.internal import internal_headers
from sqlalchemy import func, or_, select

from .config import log

AUTH_API_URL = os.getenv("AUTH_API_URL", "http://auth-api:8000").rstrip("/")


def _counted(model):
    """What counts against a quota: a network's metadata port (device_owner network:distributed) belongs to the cloud."""
    if hasattr(model, "managed_by"):   # the security group of a load balancer is not the user's
        return model.managed_by.is_(None)
    owner = getattr(model, "device_owner", None)
    return or_(owner.is_(None), owner != "network:distributed") if owner is not None else True


def check_quota(db, project_id: str | None, model, key: str) -> None:
    """413 when the project already owns `max_<key>` resources of this kind (limits live in auth-api).

    ponytail: fails open (logged) when auth-api is unreachable, like compute's quota check.
    """
    if not project_id:
        return
    try:
        r = requests.get(f"{AUTH_API_URL}/internal/projects/{project_id}/quota", headers=internal_headers(), timeout=5)
        r.raise_for_status()
        body = r.json()
        limit = body.get(f"max_{key}")
        dom = body.get("domain") or {}
    except (requests.RequestException, ValueError) as exc:
        log.warning("quota check skipped (auth-api): %s", exc)
        return
    lock_domain(db, f"networking:{project_id}")   # until the commit nobody else makes one in the project
    check_domain_caps(db, dom, {f"max_{key}": (lambda ids: db.scalar(
        select(func.count()).select_from(model).where(model.project_id.in_(ids), _counted(model))), 1)})
    if limit is None:
        return
    used = db.scalar(select(func.count()).select_from(model).where(model.project_id == project_id, _counted(model)))
    if used >= limit:
        raise HTTPException(status_code=413, detail=f"Quota exceeded: max_{key} ({limit}) reached")
