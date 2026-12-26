"""Who asks, which share they mean, how much they may have, and what the others are told."""
import logging
import os
from typing import Annotated

import requests
from fastapi import Depends, HTTPException
from shared import policy
from shared.auth_middleware import require_user_or_internal
from shared.domain import can_see, check_domain_caps, lock_domain, owns, visible_projects
from shared.events import about
from shared.internal import internal_headers
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Share, ShareNetwork, Snapshot

AUTH_API_URL = os.getenv("AUTH_API_URL", "http://auth-api:8000").rstrip("/")
LABEL = {ShareNetwork: "share network", Share: "share", Snapshot: "snapshot"}
log = logging.getLogger("file-store-api")
_rpc = None

Caller = lambda action: Annotated[dict, Depends(policy.require(f"file-store:{action}"))]   # noqa: E731
CallerOrService = lambda action: Annotated[dict, Depends(policy.require(f"file-store:{action}", require_user_or_internal))]   # noqa: E731  (container-api, as its caller)


def project_of(current: dict) -> str:
    """The project of something new. A domain token has none."""
    project = current.get("project_id") or current.get("tenant_id")
    if not project:
        raise HTTPException(400, "this needs a project-scoped token")
    return project


def find(db: Session, model, ref: str, current: dict, write: bool = False):
    """By id, or by name among what the caller sees (their own project first). `write`: locked until the commit."""
    what = LABEL[model]
    o = db.get(model, ref)
    if not o:
        q, ids = select(model).where(model.name == ref), visible_projects(current)
        named = list(db.scalars(q if ids is None else q.where(model.project_id.in_(ids))))
        named = [x for x in named if x.project_id == current.get("project_id")] or named
        if len(named) > 1:
            raise HTTPException(409, f"there are {len(named)} of the name {ref}: use the id of the {what}")
        o = named[0] if named else None
    if not o or not can_see(current, o.project_id):
        raise HTTPException(404, f"{what} not found")
    if write:
        if not owns(current, o.project_id):
            raise HTTPException(403, "Not allowed")
        o = db.get(model, o.id, with_for_update=True, populate_existing=True)
        if not o:
            raise HTTPException(404, f"{what} not found")
    return o


def rows(db: Session, model, current: dict) -> list:
    ids, q = visible_projects(current), select(model).order_by(model.created_at)
    return list(db.scalars(q if ids is None else q.where(model.project_id.in_(ids))))


def _count(model):
    return lambda db, ids: db.scalar(select(func.count()).select_from(model).where(model.project_id.in_(ids)))


def _gigabytes(db: Session, ids: list[str]) -> int:
    """Shares and snapshots: a snapshot keeps the size of its share free, so that nothing runs out of room under it."""
    return sum(db.scalar(select(func.coalesce(func.sum(m.size_gb), 0)).where(m.project_id.in_(ids))) for m in (Share, Snapshot))


USED = {"max_shares": _count(Share), "max_share_snapshots": _count(Snapshot), "max_share_gb": _gigabytes}


def check_quota(db: Session, project_id: str, **more: int) -> None:
    """413 when the project, or its domain, would have more than it may: check_quota(db, p, max_shares=1, max_share_gb=5)."""
    try:
        r = requests.get(f"{AUTH_API_URL}/internal/projects/{project_id}/quota", headers=internal_headers(), timeout=5)
        r.raise_for_status()
        limits = r.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("quota check skipped (auth-api): %s", exc)  # ponytail: fails open like the other services
        return
    lock_domain(db, f"file-store:{project_id}")   # until the commit nobody else gets room in the project
    check_domain_caps(db, limits.get("domain"), {k: (lambda ids, k=k: USED[k](db, ids), n) for k, n in more.items()})
    for key, n in more.items():
        cap = limits.get(key)
        if cap is not None and (used := USED[key](db, [project_id])) + n > cap:
            raise HTTPException(413, f"Quota exceeded: {key} is {cap}, {used} in use, {n} more asked")


def publish_event(event_type: str, payload: dict) -> None:
    """Never raises: a broker that is away does not fail a share."""
    global _rpc
    try:
        if _rpc is None:
            from shared.rpc import RPCClient
            _rpc = RPCClient()
        _rpc.publish_event(event_type, payload)
    except Exception as exc:
        log.warning("event %s not sent: %s", event_type, exc)


def event(s: Share, current: dict | None = None, **more) -> dict:
    """The payload of an event about a share; make it before the commit."""
    return {"share_id": s.id, "name": s.name, "size_gb": s.size_gb, **about(s.project_id, current), **more}
