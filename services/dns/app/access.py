"""Who asks, which zone they mean, how much they may have, and what the others are told."""
import logging
import os
import time
from typing import Annotated

import requests
from fastapi import Depends, HTTPException
from shared import policy
from shared.domain import can_see, check_domain_caps, lock_domain, owns
from shared.events import about
from shared.internal import internal_headers
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Zone

AUTH_API_URL = os.getenv("AUTH_API_URL", "http://auth-api:8000").rstrip("/")
log = logging.getLogger("dns-api")
_rpc = None

Caller = lambda action: Annotated[dict, Depends(policy.require(f"dns:{action}"))]   # noqa: E731


def project_of(current: dict) -> str:
    return current.get("project_id") or current.get("tenant_id") or ""   # "" for a domain token: no fixed project


def zone_of(db: Session, ref: str, current: dict, write: bool = False) -> Zone:
    """By id or name. `write`: locked until the commit, so that changes of one zone come one after the other."""
    z = db.get(Zone, ref) or db.scalar(select(Zone).where(Zone.name == ref.lower().rstrip(".")))
    if not z or (z.kind == "user" and not can_see(current, z.project_id)):
        raise HTTPException(404, "Zone not found")
    if write and (z.kind == "platform" or not owns(current, z.project_id)):
        raise HTTPException(403, "Zone is read-only")
    if write:
        z = db.get(Zone, z.id, with_for_update=True, populate_existing=True)
        if not z or not owns(current, z.project_id):   # deleted or handed over by the one before us
            raise HTTPException(404, "Zone not found")
    return z


def own_records(z: Zone) -> Zone:
    """Refuses a copy: its records are changed on the server that it comes from."""
    if z.type == "secondary":
        raise HTTPException(409, f"{z.name} is a copy of the zone on {', '.join(z.masters or [])}: change it there")
    return z


def bump(z: Zone) -> None:
    """A new version of a zone that is locked. That of a copy comes from the other server."""
    if z.type == "secondary":
        return
    z.serial = max(z.serial + 1, int(time.time()))
    z.status, z.error = "PENDING", None


def check_quota(db: Session, project_id: str, key: str, model, extra=(), more: int = 1) -> None:
    try:
        r = requests.get(f"{AUTH_API_URL}/internal/projects/{project_id}/quota", headers=internal_headers(), timeout=5)
        r.raise_for_status()
        body = r.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("quota check skipped (auth-api): %s", exc)  # ponytail: fails open like the other services
        return
    lock_domain(db, f"dns:{project_id}")   # after the lock on a zone, everywhere: else two requests could wait for each other

    def used(ids):
        return db.scalar(select(func.count()).select_from(model).where(model.project_id.in_(ids), *extra))
    check_domain_caps(db, body.get("domain") or {}, {f"max_{key}": (used, more)})
    limit = body.get(f"max_{key}")
    if limit is not None and used([project_id]) + more > limit:
        raise HTTPException(413, f"Quota exceeded: max_{key} ({limit}) reached")


def publish_event(event_type: str, payload: dict) -> None:
    """Never raises: a broker that is away does not fail a zone."""
    global _rpc
    try:
        if _rpc is None:
            from shared.rpc import RPCClient
            _rpc = RPCClient()
        _rpc.publish_event(event_type, payload)
    except Exception as exc:
        log.warning("event %s not sent: %s", event_type, exc)


def event(z: Zone, current: dict | None, **more) -> dict:
    """The payload of an event about a zone; make it before the commit."""
    return {"zone_id": z.id, "name": z.name, **about(z.project_id, current), **more}

