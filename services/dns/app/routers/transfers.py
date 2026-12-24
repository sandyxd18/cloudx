"""Handing a zone to another project, and the names that only an admin can take."""
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator
from shared.domain import owns, visible_projects
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError

from .. import access
from ..access import Caller, bump, check_quota, event, project_of, zone_of
from ..db import DB
from ..models import Blacklist, RecordSet, Transfer, Zone
from ..names import zone_out

router = APIRouter()
LASTS = timedelta(days=7)
NOT_FOUND = "Transfer not found, or the key is wrong"


class TransferIn(BaseModel):
    project_id: str | None = Field(default=None, max_length=64)   # only this project can take it


class AcceptIn(BaseModel):
    key: str


def _out(t: Transfer, z: Zone) -> dict:
    return {"id": t.id, "zone_id": z.id, "zone_name": z.name, "project_id": t.project_id, "target_project_id": t.target_project_id,
            "expires_at": t.expires_at.isoformat(), "created_at": t.created_at.isoformat()}


def _hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@router.post("/zones/{ref}/transfers", status_code=201)
def offer_zone(ref: str, body: TransferIn, current: Caller("transfer:create"), db: DB):
    """The key is shown only here. A new offer ends the one before."""
    z = zone_of(db, ref, current, write=True)
    db.execute(delete(Transfer).where(Transfer.zone_id == z.id))
    key = secrets.token_urlsafe(24)
    t = Transfer(zone_id=z.id, project_id=z.project_id, target_project_id=body.project_id or None, key_hash=_hash(key), expires_at=datetime.utcnow() + LASTS)
    db.add(t)
    db.commit()
    return {**_out(t, z), "key": key}


@router.get("/transfers")
def list_transfers(current: Caller("transfer:list"), db: DB):
    """What the caller's projects offer, and what is offered to them by name."""
    ids = visible_projects(current)
    q = select(Transfer, Zone).join(Zone, Zone.id == Transfer.zone_id).where(Transfer.expires_at > datetime.utcnow()).order_by(Zone.name)
    if ids is not None:
        q = q.where(Transfer.project_id.in_(ids) | Transfer.target_project_id.in_(ids))
    return {"transfers": [_out(t, z) for t, z in db.execute(q)]}


@router.delete("/transfers/{tid}", status_code=204)
def end_transfer(tid: str, current: Caller("transfer:delete"), db: DB):
    t = db.get(Transfer, tid)
    if not t or not (owns(current, t.project_id) or owns(current, t.target_project_id)):
        raise HTTPException(404, "Transfer not found")
    db.delete(t)
    db.commit()


@router.post("/transfers/{tid}/accept")
def accept_transfer(tid: str, body: AcceptIn, current: Caller("transfer:accept"), db: DB):
    """The zone and the records in it go to the caller's project. Names of the old project's ports are taken out."""
    pid = project_of(current)
    zone_id = db.scalar(select(Transfer.zone_id).where(Transfer.id == tid))
    z = db.get(Zone, zone_id, with_for_update=True, populate_existing=True) if zone_id else None
    t = db.get(Transfer, tid, populate_existing=True)   # after the lock: the one before us may have used it
    if not z or not t or t.expires_at <= datetime.utcnow() or not hmac.compare_digest(t.key_hash, _hash(body.key)) or t.target_project_id not in (None, pid):
        raise HTTPException(404, NOT_FOUND)
    if not pid:
        raise HTTPException(400, "taking over a zone needs a project-scoped token")
    if pid == z.project_id:
        raise HTTPException(400, "the zone is already in this project")
    mine = (RecordSet.zone_id == z.id, RecordSet.managed_by.is_(None))
    count = db.scalar(select(func.count()).select_from(RecordSet).where(*mine))
    check_quota(db, pid, "zones", Zone, (Zone.kind == "user",))
    if count:
        check_quota(db, pid, "recordsets", RecordSet, (RecordSet.managed_by.is_(None),), count)
    before = z.project_id
    db.execute(delete(RecordSet).where(RecordSet.zone_id == z.id, RecordSet.managed_by.is_not(None)))
    db.execute(update(RecordSet).where(*mine).values(project_id=pid))
    db.delete(t)
    z.project_id = pid
    bump(z)
    told = event(z, current, previous_project_id=before)
    db.commit()
    access.publish_event("dns.zone.transfer", told)
    return zone_out(db, z)


# ── names that only an admin can take ──────────────────────────────────────────

class BlacklistIn(BaseModel):
    pattern: str = Field(max_length=253)
    description: str | None = Field(default=None, max_length=255)

    @field_validator("pattern")
    @classmethod
    def _p(cls, v):
        v = v.strip().lower().rstrip(".")
        if not re.fullmatch(r"[a-z0-9.*-]+", v):
            raise ValueError("a pattern is a zone name in which * stands for any text")
        return v


def _pattern(b: Blacklist) -> dict:
    return {"id": b.id, "pattern": b.pattern, "description": b.description}


@router.get("/blacklists")
def list_blacklists(current: Caller("blacklist:list"), db: DB):
    return {"blacklists": [_pattern(b) for b in db.scalars(select(Blacklist).order_by(Blacklist.pattern))]}


@router.post("/blacklists", status_code=201)
def create_blacklist(body: BlacklistIn, current: Caller("blacklist:create"), db: DB):
    """Zones that exist stay."""
    b = Blacklist(pattern=body.pattern, description=body.description)
    db.add(b)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "this pattern is on the list already") from None
    return _pattern(b)


@router.delete("/blacklists/{bid}", status_code=204)
def delete_blacklist(bid: str, current: Caller("blacklist:delete"), db: DB):
    b = db.get(Blacklist, bid)
    if not b:
        raise HTTPException(404, "Pattern not found")
    db.delete(b)
    db.commit()
