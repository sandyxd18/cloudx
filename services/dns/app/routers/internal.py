"""For the other services: automatic names, and what dns-worker reads and reports."""
import logging
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from shared.auth_middleware import InternalAuth
from shared.dns_validate import normalize_zone_name
from sqlalchemy import select, update

from .. import access
from ..access import bump, event
from ..db import ADMIN_EMAIL, BASE, DB, NAME_SERVERS
from ..models import Node, RecordSet, Secondary, Served, Zone
from ..names import is_reverse, proof_of, text_proof, zone_view
from ..records import checked
from .files import leads

log = logging.getLogger("dns-api")
router = APIRouter(prefix="/internal", dependencies=[InternalAuth])
PROOF_LOST = timedelta(days=7)      # how long a proof may be missing before it does not count any more
NODE_LOST = timedelta(seconds=60)   # after this long without a report, a zone does not wait for a worker


class RegisterIn(BaseModel):
    owner: str
    project_id: str | None = None
    fqdn: str
    type: str = "A"
    records: list[str]
    scope: str = "public"   # of the platform zone; "user": the best matching zone of the project; "reverse": a reverse zone of an admin


def _zones_for(db, body: RegisterIn) -> list[Zone]:
    if body.scope == "user":   # a port's name: only ever in a zone of the port's own project
        return db.scalars(select(Zone).where(Zone.kind == "user", Zone.type == "primary", Zone.project_id == body.project_id)).all() if body.project_id else []
    if body.scope == "reverse":
        return [z for z in db.scalars(select(Zone).where(Zone.kind == "user", Zone.proof == "admin")) if is_reverse(z)]
    return db.scalars(select(Zone).where(Zone.kind == "platform")).all()


@router.post("/records")
def register_record(body: RegisterIn, db: DB):
    rtype = body.type.upper()
    if rtype not in (("PTR",) if body.scope == "reverse" else ("A", "AAAA", "CNAME")) or ":" not in body.owner:
        raise HTTPException(400, "type must be A, AAAA or CNAME (PTR in a reverse zone) and owner '<type>:<id>'")
    try:
        fqdn = normalize_zone_name(body.fqdn)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    z = max((x for x in _zones_for(db, body) if fqdn.endswith("." + x.name)), key=lambda x: len(x.name), default=None)
    if not z and body.scope in ("user", "reverse"):
        raise HTTPException(404, "there is no zone for this name")
    if not z or (body.scope not in ("user", "reverse") and z.scope != body.scope):
        raise HTTPException(400, "fqdn is not inside a platform zone of that scope")
    old = db.scalar(select(RecordSet).where(RecordSet.managed_by == body.owner))
    locked = {x.id: x for x in db.scalars(select(Zone).where(Zone.id.in_({z.id, old.zone_id if old else z.id})).order_by(Zone.id).with_for_update())}
    if z.id not in locked:
        raise HTTPException(404, "there is no zone for this name")
    name, rtype, data = checked(db, z, fqdn + ".", rtype, body.records, instead_of=old)
    clash = db.scalar(select(RecordSet).where(RecordSet.zone_id == z.id, RecordSet.name == name, RecordSet.type == rtype))
    if clash and clash is not old:
        raise HTTPException(409, "name already taken")
    if old and (old.zone_id, old.name, old.type, old.records) == (z.id, name, rtype, data):
        return {"zone": z.name, "name": name}  # unchanged: do not bump the serial
    if old:
        if old.zone_id != z.id and old.zone_id in locked:
            bump(locked[old.zone_id])
        db.delete(old)
        db.flush()
    db.add(RecordSet(zone_id=z.id, project_id=body.project_id, name=name, type=rtype, records=data, managed_by=body.owner))
    bump(z)
    db.commit()
    return {"zone": z.name, "name": name}


@router.delete("/records", status_code=204)
def unregister_record(owner: str, db: DB):
    r = db.scalar(select(RecordSet).where(RecordSet.managed_by == owner))
    if r:
        z = db.get(Zone, r.zone_id, with_for_update=True, populate_existing=True)
        db.delete(r)
        if z:
            bump(z)
        db.commit()


@router.get("/records")
def list_managed(db: DB, host: str | None = None):
    """What there is, the reverse zones that can take the names of floating IPs, and whether this worker is the one to compare."""
    rows = db.scalars(select(RecordSet).where(RecordSet.managed_by.isnot(None), ~RecordSet.managed_by.like("platform:%"))).all()
    zones = {z.id: z for z in db.scalars(select(Zone))}
    return {"leads": leads(db, host), "owners": [r.managed_by for r in rows], "reverse": sorted(z.name for z in zones.values() if is_reverse(z)),
            "records": {r.managed_by: {"fqdn": f"{r.name}.{zones[r.zone_id].name}", "type": r.type, "records": r.records} for r in rows}}


@router.get("/state")
def state(db: DB):
    # the zones first: records that are newer than their zone's serial come again with the next one
    zones = {z.name: z for z in db.scalars(select(Zone).order_by(Zone.name))}
    now, records, secondaries, keyed = datetime.utcnow(), {}, {}, {}
    for r in db.scalars(select(RecordSet).order_by(RecordSet.name, RecordSet.type)):
        records.setdefault(r.zone_id, []).append({"name": r.name, "type": r.type, "ttl": r.ttl, "records": r.records})
    for s in db.scalars(select(Secondary).order_by(Secondary.address)):
        if s.key_name:   # apart, so that a worker of before does not take it for one without a key
            keyed.setdefault(s.zone_id, []).append({"address": s.address, "name": s.key_name, "secret_id": s.secret_id})
        else:
            secondaries.setdefault(s.zone_id, []).append(s.address)
    views = [zone_view(z, zones) for z in zones.values()]
    # the version that a worker made, for zones that are signed or copied; 0 when there is none that may be used
    made = {z.id: z.file.serial if z.file and z.file.serial is not None and z.file.expires_at > now else 0 for z in zones.values() if z.key or z.type == "secondary"}
    return {"base": BASE, "hostmaster_default": ADMIN_EMAIL, "name_servers": NAME_SERVERS,
            "zones": [{**v, "trusted": v["proof"] is not None, "recordsets": records.get(v["id"], []), "secondaries": secondaries.get(v["id"], []),
                       "keyed": keyed.get(v["id"], []), "file": made.get(v["id"])} for v in views]}


class ServedIn(BaseModel):
    serial: int
    error: str | None = Field(default=None, max_length=1000)


class ReportIn(BaseModel):
    host: str
    zones: dict[str, ServedIn]


@router.post("/served")
def served(body: ReportIn, db: DB):
    """What the name servers of a host really answer with. A zone is ACTIVE when all hosts that live have its last version."""
    now = datetime.utcnow()
    node = db.get(Node, body.host)
    if node:
        node.seen_at = now
    else:
        db.add(Node(host=body.host, seen_at=now))
    db.flush()
    zones = {z.id: z for z in db.scalars(select(Zone))}
    mine = {s.zone_id: s for s in db.scalars(select(Served).where(Served.host == body.host))}
    for zid in body.zones.keys() & zones.keys():
        new, s = body.zones[zid], mine.get(zid)
        if not s:
            db.add(Served(zone_id=zid, host=body.host, serial=new.serial, error=new.error))
        elif (s.serial, s.error) != (new.serial, new.error):
            s.serial, s.error = new.serial, new.error
    db.flush()
    live = set(db.scalars(select(Node.host).where(Node.seen_at > now - NODE_LOST)))
    reports: dict[str, dict[str, Served]] = {}
    for s in db.scalars(select(Served).where(Served.host.in_(live))):
        reports.setdefault(s.zone_id, {})[s.host] = s
    failed = []
    for z in zones.values():
        seen = reports.get(z.id, {})
        error = (z.file.error if z.file else None) or next((s.error for _, s in sorted(seen.items()) if s.error), None)
        good = (lambda have: have == z.serial and z.file is not None) if z.type == "secondary" else (lambda have: have >= z.serial and (not z.key or (z.file is not None and z.file.serial == z.serial)))   # noqa: B023
        status = "ERROR" if error else "ACTIVE" if live and all(h in seen and good(seen[h].serial) for h in live) else "PENDING"
        if (z.status, z.error) == (status, error):
            continue
        if error and z.error != error:
            failed.append(event(z, None, reason=error))
        db.execute(update(Zone).where(Zone.id == z.id, Zone.serial == z.serial).values(status=status, error=error))   # not when it is newer by now
    db.commit()
    for payload in failed:
        access.publish_event("dns.zone.error", payload)
    return {"ok": True}


# ── whose a zone's name is ─────────────────────────────────────────────────────

def _next_check(z: Zone) -> datetime:
    if z.proof_checked_at is None:
        return datetime.min
    if z.proof in ("delegated", "txt"):
        return z.proof_checked_at + timedelta(days=1)
    young = z.proof_checked_at - z.created_at < timedelta(hours=1)
    return z.proof_checked_at + (timedelta(seconds=55) if young else timedelta(hours=1))


@router.get("/proofs")
def due_proofs(db: DB, host: str | None = None):
    """The zones whose proof the worker should look for now, the longest waiting first."""
    if not leads(db, host):
        return {"zones": []}
    now = datetime.utcnow()
    zones = [z for z in db.scalars(select(Zone).where(Zone.kind == "user", Zone.proof.is_distinct_from("admin"))) if proof_of(z, {}) != "private" and _next_check(z) <= now]
    zones.sort(key=lambda z: z.proof_checked_at or datetime.min)
    return {"zones": [{"id": z.id, "name": z.name, "name_server": NAME_SERVERS[0], "name_servers": NAME_SERVERS, **text_proof(z)} for z in zones[:50]]}


class ProofIn(BaseModel):
    found: Literal["delegated", "txt", "none", "unknown"]   # unknown: the internet did not answer


@router.post("/zones/{zid}/proof")
def zone_proof(zid: str, body: ProofIn, db: DB):
    z = db.get(Zone, zid)
    if z and z.kind == "user" and z.proof != "admin":
        now = datetime.utcnow()
        z.proof_checked_at = now
        if body.found in ("delegated", "txt"):
            z.proof, z.proof_failed_since = body.found, None
        elif body.found == "none" and z.proof in ("delegated", "txt"):
            z.proof_failed_since = z.proof_failed_since or now
            if now - z.proof_failed_since >= PROOF_LOST:
                log.warning("zone %s is not proven any more: the resolver stops serving it", z.name)
                z.proof, z.proof_failed_since = None, None
        db.commit()
    return {"ok": True}
