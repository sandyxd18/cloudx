"""Zones, their files, and the secondaries that may copy them."""
import ipaddress
import time

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field, field_validator
from shared import policy
from shared.dns_render import hostmaster_from_email, render_zone
from shared.dns_validate import TTL_MAX, TTL_MIN, normalize_email, normalize_zone_name
from shared.domain import sees_all, visible_projects
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from .. import access
from ..access import Caller, bump, check_quota, event, project_of, zone_of
from ..db import DB, NAME_SERVER
from ..models import RecordSet, Secondary, Served, Transfer, Zone
from ..names import check_name, zone_out, zone_view
from ..records import new_problems
from ..zonefile import MAX_TEXT, ZoneFile
from .recordsets import readable

router = APIRouter()
UNMANAGED = (RecordSet.managed_by.is_(None),)


class ZoneUpdate(BaseModel):
    email: str | None = None
    ttl: int | None = Field(default=None, ge=TTL_MIN, le=TTL_MAX)
    description: str | None = Field(default=None, max_length=255)   # null takes it away
    trusted: bool | None = None   # admins only: whether the name is the project's, whatever the internet says

    @field_validator("email")
    @classmethod
    def _e(cls, v):
        return v if v is None else normalize_email(v)


class ZoneIn(ZoneUpdate):
    name: str
    ttl: int = Field(default=300, ge=TTL_MIN, le=TTL_MAX)
    scope: str = "public"

    @field_validator("name")
    @classmethod
    def _n(cls, v):
        return normalize_zone_name(v)

    @field_validator("scope")
    @classmethod
    def _s(cls, v):
        if v not in ("public", "internal"):
            raise ValueError("scope must be public or internal")
        return v


@router.post("/zones", status_code=201)
def create_zone(body: ZoneIn, current: Caller("zone:create"), db: DB):
    pid = project_of(current)
    check_quota(db, pid, "zones", Zone, (Zone.kind == "user",))
    check_name(db, body.name, pid, current)
    z = Zone(name=body.name, project_id=pid, scope=body.scope, ttl=body.ttl, serial=int(time.time()), description=body.description,
             email=body.email or f"hostmaster@{body.name}", proof="admin" if sees_all(current) else None)
    db.add(z)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Zone already exists") from None
    access.publish_event("dns.zone.create", event(z, current))
    return zone_out(db, z)


@router.get("/zones")
def list_zones(current: Caller("zone:list"), db: DB, proof: str | None = None, name: str = ""):
    """`proof`: only the zones of users with this proof, `none` for those without. `name`: only names with this text."""
    ids = visible_projects(current)
    q = select(Zone).order_by(Zone.name)
    if ids is not None:
        q = q.where((Zone.kind == "platform") | Zone.project_id.in_(ids or [project_of(current)]))
    zones = {z.name: z for z in db.scalars(q)}   # with all of a project, so also what is above its zones
    out = [zone_view(z, zones) for z in zones.values() if name.lower() in z.name]
    return {"zones": [z for z in out if proof is None or (z["kind"] == "user" and (z["proof"] or "none") == proof)]}


@router.get("/zones/{ref}")
def get_zone(ref: str, current: Caller("zone:show"), db: DB):
    return zone_out(db, zone_of(db, ref, current))


@router.patch("/zones/{ref}")
def update_zone(ref: str, body: ZoneUpdate, current: Caller("zone:update"), db: DB):
    z = zone_of(db, ref, current, write=True)
    if body.trusted is not None:
        policy.check("dns:zone:trust", current)
        if not sees_all(current):
            raise HTTPException(403, "only an admin can say whether a zone is trusted")
        z.proof, z.proof_failed_since = "admin" if body.trusted else None, None
    if "description" in body.model_fields_set:
        z.description = body.description
    if (body.email or z.email, body.ttl or z.ttl) != (z.email, z.ttl):
        z.email, z.ttl = body.email or z.email, body.ttl or z.ttl
        bump(z)
    told = event(z, current, change=", ".join(sorted(body.model_fields_set)))
    db.commit()
    access.publish_event("dns.zone.update", told)
    return zone_out(db, z)


@router.post("/zones/{ref}/verify", status_code=202)
def verify_zone(ref: str, current: Caller("zone:verify"), db: DB):
    """Look for the proof now, instead of at the next check."""
    z = zone_of(db, ref, current, write=True)
    z.proof_checked_at = None
    db.commit()
    return zone_out(db, z)


@router.delete("/zones/{ref}", status_code=204)
def delete_zone(ref: str, current: Caller("zone:delete"), db: DB):
    z = zone_of(db, ref, current, write=True)
    told = event(z, current)
    for part in (RecordSet, Secondary, Served, Transfer):
        db.execute(delete(part).where(part.zone_id == z.id))
    db.delete(z)
    db.commit()
    access.publish_event("dns.zone.delete", told)


# ── zone files ─────────────────────────────────────────────────────────────────

@router.get("/zones/{ref}/export", response_class=PlainTextResponse)
def export_zone(ref: str, current: Caller("zone:export"), db: DB):
    """The zone as a file that BIND and other name servers read, with the records that the caller may see."""
    z = zone_of(db, ref, current)
    rows = [{"name": r.name, "type": r.type, "ttl": r.ttl, "records": r.records} for r in db.scalars(readable(select(RecordSet), z, current))]
    text = render_zone({"name": z.name, "ttl": z.ttl, "serial": z.serial}, rows, NAME_SERVER + ".", hostmaster_from_email(z.email))
    return PlainTextResponse(text, media_type="text/dns")


class ImportIn(BaseModel):
    zone_file: str = Field(max_length=MAX_TEXT)
    replace: bool = False   # also delete the records that are not in the file


@router.post("/zones/{ref}/import")
def import_zone(ref: str, body: ImportIn, current: Caller("zone:import"), db: DB):
    """All of a file or, when one line is wrong, nothing. A name and type in the file takes the place of the same in the zone."""
    z = zone_of(db, ref, current, write=True)
    f = ZoneFile(body.zone_file, z.name)
    have = {(r.name, r.type): r for r in db.scalars(select(RecordSet).where(RecordSet.zone_id == z.id))}
    before = {k: r.records for k, r in have.items()}
    out = {"created": 0, "updated": 0, "unchanged": 0, "deleted": 0}
    gone = [r for k, r in have.items() if body.replace and k not in f.sets and not r.managed_by]
    new = []
    for (name, rtype), s in f.sets.items():
        r, ttl = have.get((name, rtype)), None if s["ttl"] == z.ttl else s["ttl"]
        if r and sorted(r.records) == sorted(s["records"]) and (r.ttl == ttl or r.managed_by):
            out["unchanged"] += 1
        elif r and r.managed_by:
            f.errors.append({"line": s["line"], "text": f"{name} {rtype}", "reason": f"this record is managed by {r.managed_by}"})
        elif r:
            r.records, r.ttl = s["records"], ttl
            out["updated"] += 1
        else:
            new.append(RecordSet(zone_id=z.id, project_id=z.project_id, name=name, type=rtype, records=s["records"], ttl=ttl))
    after = {**{k: r.records for k, r in have.items() if r not in gone}, **{(r.name, r.type): r.records for r in new}}
    lines = {name: s["line"] for (name, _), s in f.sets.items()}
    for p in new_problems(z, before, after):   # each line is right, but not all of them together
        f.errors.append({"line": lines.get(p.split()[0], 0), "text": "", "reason": p})
    f.errors.sort(key=lambda e: e["line"])
    if f.errors:
        db.rollback()
        said = "; ".join(f"line {e['line']}: {e['reason']}" for e in f.errors[:20])
        return JSONResponse({"detail": f"Nothing was imported. {said}", "errors": f.errors}, 400)
    if len(new) > len(gone):
        with db.no_autoflush:
            check_quota(db, z.project_id, "recordsets", RecordSet, UNMANAGED, len(new) - len(gone))
    for r in gone:
        db.delete(r)
    db.flush()
    db.add_all(new)
    out.update(created=len(new), deleted=len(gone))
    told = event(z, current, change="import")
    if out["created"] or out["updated"] or out["deleted"]:
        bump(z)
        db.commit()
        access.publish_event("dns.zone.update", told)
    return {**out, "ignored": f.ignored, "notes": f.notes}


# ── secondaries ────────────────────────────────────────────────────────────────

class SecondaryIn(BaseModel):
    address: str

    @field_validator("address")
    @classmethod
    def _a(cls, v):
        ip = ipaddress.ip_address(v.strip())
        if ip.is_loopback or ip.is_unspecified or ip.is_multicast:
            raise ValueError("address not allowed")
        return str(ip)


@router.post("/zones/{ref}/secondaries", status_code=201)
def add_secondary(ref: str, body: SecondaryIn, current: Caller("secondary:create"), db: DB):
    z = zone_of(db, ref, current, write=True)
    if z.scope != "public":
        raise HTTPException(400, "Internal zones cannot have secondaries")
    if db.scalar(select(Secondary).where(Secondary.zone_id == z.id, Secondary.address == body.address)):
        raise HTTPException(409, "Secondary already registered")
    s = Secondary(zone_id=z.id, address=body.address)
    db.add(s)
    bump(z)
    told = event(z, current, change=f"secondary {body.address}")
    db.commit()
    access.publish_event("dns.zone.update", told)
    return {"id": s.id, "zone_id": z.id, "address": s.address}


@router.get("/zones/{ref}/secondaries")
def list_secondaries(ref: str, current: Caller("secondary:list"), db: DB):
    z = zone_of(db, ref, current)
    return {"secondaries": [{"id": s.id, "zone_id": z.id, "address": s.address}
                            for s in db.scalars(select(Secondary).where(Secondary.zone_id == z.id))]}


@router.delete("/zones/{ref}/secondaries/{sid}", status_code=204)
def delete_secondary(ref: str, sid: str, current: Caller("secondary:delete"), db: DB):
    z = zone_of(db, ref, current, write=True)
    s = db.get(Secondary, sid)
    if not s or s.zone_id != z.id:
        raise HTTPException(404, "Secondary not found")
    told = event(z, current, change=f"secondary {s.address}")
    db.delete(s)
    bump(z)
    db.commit()
    access.publish_event("dns.zone.update", told)
