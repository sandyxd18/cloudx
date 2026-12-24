"""For dns-worker: zones that one worker makes for all name servers, because every try gives another text (signatures) or to ask
the other server only once (copies)."""
import time
from datetime import datetime, timedelta

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from shared.auth_middleware import InternalAuth
from sqlalchemy import select

from ..db import DB, NAME_SERVERS
from ..models import Key, Node, RecordSet, Zone, ZoneContent

router = APIRouter(prefix="/internal", dependencies=[InternalAuth])
LEADS = timedelta(seconds=20)       # a worker reports every 5 seconds
SIGNED_FOR = timedelta(days=14)
SIGN_AGAIN = timedelta(days=7)
RETRY = timedelta(seconds=60)
MAX_CONTENT = 20_000_000


def leads(db, host: str | None) -> bool:
    """Whether this worker does what one is enough for: of those that live, the first by name. Two at once do no harm."""
    if not host:
        return True   # a worker of before, there is only one
    return db.scalar(select(Node.host).where(Node.seen_at > datetime.utcnow() - LEADS).order_by(Node.host).limit(1)) in (host, None)


def _due(z: Zone, now: datetime) -> bool:
    f = z.file
    if f is None or f.next_at <= now:
        return True
    return z.type == "primary" and f.serial != z.serial and not f.error


@router.get("/files/due")
def due_files(db: DB, host: str | None = None):
    if not leads(db, host):
        return {"zones": []}
    now, out = datetime.utcnow(), []
    for z in db.scalars(select(Zone).where((Zone.type == "secondary") | Zone.id.in_(select(Key.zone_id))).order_by(Zone.name)):
        if not _due(z, now):
            continue
        job = {"id": z.id, "name": z.name, "type": z.type}
        if z.type == "secondary":
            job.update(masters=z.masters, key=z.master_key, have=z.file.serial if z.file else None)
        else:   # a new version, when that of now may be at secondaries without signatures, or with those that end soon
            serial = z.serial if z.file and z.file.serial not in (None, z.serial) else max(z.serial + 1, int(time.time()))
            job.update(serial=serial, of=z.serial, ttl=z.ttl, email=z.email, key={"tag": z.key.tag, "public_key": z.key.public_key, "secret_id": z.key.secret_id},
                       valid=int(SIGNED_FOR.total_seconds()),
                       recordsets=[{"name": r.name, "type": r.type, "ttl": r.ttl, "records": r.records}
                                   for r in db.scalars(select(RecordSet).where(RecordSet.zone_id == z.id).order_by(RecordSet.name, RecordSet.type))])
        out.append(job)
    return {"name_servers": NAME_SERVERS, "zones": out[:50]}


@router.get("/files/{zid}")
def read_file(zid: str, db: DB):
    f = db.get(ZoneContent, zid)
    if not f or f.serial is None:
        raise HTTPException(404, "there is no file of this zone")
    return {"serial": f.serial, "content": f.content}


class FileIn(BaseModel):
    serial: int | None = Field(default=None, ge=0, lt=2 ** 32)
    of: int | None = None                # signed: the version of the zone that the records are from
    content: str | None = Field(default=None, max_length=MAX_CONTENT)   # None with a serial: the same as before
    refresh: int = 3600                  # copies: when to look again, and how long it is good without that
    expire: int = 1209600
    error: str | None = Field(default=None, max_length=500)


@router.put("/files/{zid}")
def write_file(zid: str, body: FileIn, db: DB):
    now = datetime.utcnow()
    z = db.get(Zone, zid, with_for_update=True, populate_existing=True)
    if not z or (z.type == "primary" and not db.get(Key, zid)):
        raise HTTPException(404, "the zone is gone, or not signed any more")
    f = db.get(ZoneContent, zid, populate_existing=True)
    if not f:
        f = ZoneContent(zone_id=zid, next_at=now)
        db.add(f)
    if body.error or body.serial is None:
        f.error, f.next_at = body.error or "nothing was made", now + RETRY
    elif z.type == "primary":
        if f.serial == body.serial:   # another worker was faster: its text is out already
            return {"serial": f.serial}
        if body.of != z.serial:
            raise HTTPException(409, "the zone has changed meanwhile")
        if body.serial != z.serial:
            z.serial, z.status = body.serial, "PENDING"
        f.serial, f.content, f.error, f.made_at, f.expires_at, f.next_at = body.serial, body.content, None, now, now + SIGNED_FOR, now + SIGNED_FOR - SIGN_AGAIN
    else:
        if body.content is not None:
            f.serial, f.content = body.serial, body.content
        elif f.serial != body.serial:
            raise HTTPException(409, "there is no such version")
        if z.serial != body.serial:
            z.serial, z.status = body.serial, "PENDING"
        f.error, f.made_at = None, now
        f.next_at, f.expires_at = now + timedelta(seconds=min(max(body.refresh, 60), 3600)), now + timedelta(seconds=min(max(body.expire, 3600), 90 * 86400))
    db.commit()
    return {"serial": f.serial}
