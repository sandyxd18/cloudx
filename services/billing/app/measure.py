"""Segments out of collections: billing-worker says what there is of a kind, and this keeps what changed."""
import logging
import time
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Annotated

import requests
from fastapi import APIRouter, HTTPException
from pydantic import AwareDatetime, BaseModel, Field, StringConstraints
from shared import catalog
from shared.auth_middleware import InternalAuth
from shared.events import TYPES
from shared.internal import internal_headers
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import COLLECT, DB, lock
from .models import Collection, Segment, UsageRecord, now, utc

log = logging.getLogger("billing-api")
router = APIRouter(dependencies=[InternalAuth])

LOOKUP_SECONDS = 20    # for the times of deletion of one collection; the rest ends when it was last seen
HANDOVER = timedelta(days=1)
KINDS = {"server": ("vcpu", "ram"), "volume": ("volume",), "floating_ip": ("floating_ip",),
         "load_balancer": ("load_balancer", "load_balancer_nlb", "load_balancer_alb"), "snapshot": ("snapshot",), "backup": ("backup",),
         "image": ("image",), "bucket": ("object_storage",), "share": ("share",), "container": ("container_vcpu", "container_ram"),
         "lease": ("vcpu", "ram")}
ENDS = [name for name, t in TYPES.items() if t.ends_resource and t.resource_type in KINDS]


class Resource(BaseModel):
    id: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    project_id: Annotated[str, StringConstraints(max_length=64)] | None = None
    name: str | None = None
    created_at: datetime | None = None
    volume_type: Annotated[str, StringConstraints(max_length=255)] | None = None
    usage: dict[str, Annotated[Decimal, Field(ge=0, lt=10 ** 15)]] | None = Field(
        default_factory=dict, description="amount of each type; null when that cannot be told now, then it stays as it was")


class CollectionIn(BaseModel):
    taken_at: AwareDatetime
    resources: list[Resource]


@router.get("/billing/collections")
def collections(db: DB) -> dict[str, datetime]:
    return {c.kind: utc(c.seen_at) for c in db.scalars(select(Collection))}


@router.post("/billing/collections/{kind}")
def collect(kind: str, data: CollectionIn, db: DB):
    """All resources of a kind at `taken_at`. Those that are missing are gone."""
    if kind not in KINDS:
        raise HTTPException(status_code=404, detail=f"unknown kind '{kind}'")
    if bad := {t for r in data.resources for t in r.usage or ()} - set(KINDS[kind]):
        raise HTTPException(status_code=422, detail=f"a {kind} has no {', '.join(sorted(bad))}")
    if data.taken_at > now() + timedelta(minutes=1):
        raise HTTPException(status_code=422, detail="taken_at is in the future; check the clocks of the controllers")
    listed = {r.id for r in data.resources}
    gone = set(db.scalars(select(Segment.resource_id).where(Segment.kind == kind, Segment.ended_at.is_(None)))) - listed
    db.rollback()   # event-api is asked without a transaction
    ends = _deletion_times(sorted(gone))

    lock(db, COLLECT)
    seen = db.get(Collection, kind)
    if seen and data.taken_at <= utc(seen.seen_at):
        db.rollback()
        return {"applied": False, "opened": 0, "closed": 0}   # another worker was faster, and knows better
    opened, closed = _apply(db, kind, data, utc(seen.seen_at) if seen else None, ends)
    if seen:
        seen.seen_at = data.taken_at
    else:
        db.add(Collection(kind=kind, seen_at=data.taken_at))
    db.commit()
    return {"applied": True, "opened": opened, "closed": closed}


def _apply(db: Session, kind: str, data: CollectionIn, prev: datetime | None, ends: dict[str, datetime]) -> tuple[int, int]:
    at = data.taken_at
    resources = {r.id: r for r in data.resources}
    want = {(rtype, r.id): amount.quantize(Decimal("0.0001")) for r in resources.values() if r.project_id
            for rtype, amount in (r.usage or {}).items() if amount > 0}
    closed, changed = 0, set()
    for seg in db.scalars(select(Segment).where(Segment.kind == kind, Segment.ended_at.is_(None))).all():
        key, r = (seg.resource_type, seg.resource_id), resources.get(seg.resource_id)
        if r and (r.usage is None or (want.get(key) == seg.amount and r.project_id == seg.project_id and seg.volume_type in (None, r.volume_type or seg.volume_type))):
            want.pop(key, None)
            seg.volume_type = seg.volume_type or r.volume_type   # an older worker did not tell
            if r.name and seg.resource_name != r.name[:255]:
                seg.resource_name = r.name[:255]
            continue
        # a change shows now; what is gone went at the time of its event, or right after it was last seen
        end = at if r else min(max(ends.get(seg.resource_id) or prev or at, prev or at), at)
        if end <= utc(seg.started_at):
            db.delete(seg)
        else:
            seg.ended_at = end
        closed += 1
        changed.add(key)
    db.flush()   # the ends first: there is one open segment for each type of a resource
    handover = _handover(db, kind, at) if prev is None else None
    for (rtype, rid), amount in want.items():
        r = resources[rid]
        made = utc(r.created_at) if r.created_at else None
        if (rtype, rid) in changed:
            start = at
        elif prev is None:   # the first time: from where the records of 1.0 stop, never the whole past
            start = max(handover, made or handover)
        else:   # not there last time: new since then, or it was stopped until now
            start = made if made and made > prev - timedelta(minutes=1) else at
        db.add(Segment(kind=kind, project_id=r.project_id, resource_type=rtype, resource_id=rid, resource_name=(r.name or "")[:255] or None,
                       volume_type=r.volume_type, amount=amount, started_at=start))
    return len(want), closed


def _handover(db: Session, kind: str, at: datetime) -> datetime:
    if kind == "lease":   # 1.0 did not charge them; its records of vcpu and ram are those of servers
        return at
    last = db.scalar(select(func.max(UsageRecord.period_end)).where(UsageRecord.resource_type.in_(KINDS[kind]), UsageRecord.period_end <= at))
    return utc(last) if last and utc(last) > at - HANDOVER else at


def measured(db: Session, resource_type: str, resource_id: str | None, end: datetime) -> bool:
    """Whether segments have the usage until `end` already: a billing-worker of 1.0 still sends hours during the upgrade."""
    return resource_id is not None and db.scalar(select(Segment.id).where(
        Segment.resource_type == resource_type, Segment.resource_id == resource_id, Segment.started_at < end).limit(1)) is not None


def _deletion_times(ids: list[str]) -> dict[str, datetime]:
    """When the resources were deleted, as far as event-api knows and answers in time."""
    found, stop = {}, time.monotonic() + LOOKUP_SECONDS
    for rid in ids:
        if time.monotonic() > stop:
            log.warning("no time left to look up when %s resources were deleted", len(ids))
            break
        try:
            r = requests.get(f"{catalog.url('event').rstrip('/')}/events/logs", headers=internal_headers(), timeout=5,
                             params={"resource_id": rid, "event_type": ENDS, "source": "system", "limit": 1})
            r.raise_for_status()
            if when := next((e["timestamp"] for e in r.json() if e.get("event_type") in ENDS and e.get("source") == "system"), None):
                found[rid] = utc(datetime.fromisoformat(when.replace("Z", "+00:00")))
        except Exception as e:   # they all would fail
            log.warning("cannot look up when resources were deleted: %s", e)
            break
    return found
