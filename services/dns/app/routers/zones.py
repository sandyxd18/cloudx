"""Zones, their files, and the secondaries that may copy them."""
import base64
import binascii
import ipaddress
import os
import time
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field, field_validator
from shared import dns_names, outbound, policy
from shared.dns_render import hostmaster_from_email, render_zone
from shared.dns_validate import LABEL, TTL_MAX, TTL_MIN, normalize_email, normalize_zone_name
from shared.domain import sees_all, visible_projects
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from .. import access, keys
from ..access import Caller, bump, check_quota, event, own_records, project_of, zone_of
from ..db import DB, NAME_SERVERS
from ..models import Key, RecordSet, Secondary, Served, Transfer, Zone, ZoneContent
from ..names import check_name, zone_out, zone_view
from ..records import new_problems
from ..zonefile import MAX_TEXT, ZoneFile
from .recordsets import readable

router = APIRouter()
UNMANAGED = (RecordSet.managed_by.is_(None),)


class TsigIn(BaseModel):
    """A key that the other server knows too."""
    name: str
    algorithm: Literal["hmac-sha256", "hmac-sha384", "hmac-sha512", "hmac-sha224", "hmac-sha1"] = "hmac-sha256"
    secret: str = Field(max_length=512)

    @field_validator("name")
    @classmethod
    def _n(cls, v):
        n = v.strip().lower().rstrip(".")
        if len(n) > 253 or not all(LABEL.match(x) for x in n.split(".")):
            raise ValueError("the name of the key is not a DNS name")
        return n

    @field_validator("secret")
    @classmethod
    def _s(cls, v):
        try:
            if base64.b64decode(v.strip(), validate=True):
                return v.strip()
        except binascii.Error:
            pass
        raise ValueError("the secret of the key is not base64")


def master(v: str) -> str:
    """An address that a worker may connect to for a user: it reaches much that users must not."""
    ip = str(ipaddress.ip_address(v.strip()))
    if ip in (*dns_names.public_addresses(), os.getenv("DNS_RESOLVER_ADDRESS", "").strip()) or not outbound.allowed(ip):
        raise ValueError(f"{ip} is not a public address; an admin can allow a network with outbound_allowed_networks")
    return ip


class ZoneUpdate(BaseModel):
    email: str | None = None
    ttl: int | None = Field(default=None, ge=TTL_MIN, le=TTL_MAX)
    description: str | None = Field(default=None, max_length=255)   # null takes it away
    masters: list[str] | None = Field(default=None, min_length=1, max_length=4)   # of a secondary zone: the servers to copy it from
    tsig: TsigIn | None = None    # null takes it away
    trusted: bool | None = None   # admins only: whether the name is the project's, whatever the internet says

    @field_validator("email")
    @classmethod
    def _e(cls, v):
        return v if v is None else normalize_email(v)

    @field_validator("masters")
    @classmethod
    def _m(cls, v):
        return v if v is None else list(dict.fromkeys(master(a) for a in v))


class ZoneIn(ZoneUpdate):
    name: str
    ttl: int = Field(default=300, ge=TTL_MIN, le=TTL_MAX)
    scope: str = "public"
    type: Literal["primary", "secondary"] = "primary"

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
    if (body.type == "secondary") != bool(body.masters) or (body.tsig and not body.masters):
        raise HTTPException(400, "a secondary zone needs masters, the servers to copy it from; only a secondary zone has them")
    pid = project_of(current)
    check_name(db, body.name, pid, current)
    check_quota(db, pid, "zones", Zone, (Zone.kind == "user",))
    z = Zone(name=body.name, project_id=pid, scope=body.scope, ttl=body.ttl, serial=int(time.time()), description=body.description,
             email=body.email or f"hostmaster@{body.name}", proof="admin" if sees_all(current) else None, type=body.type, masters=body.masters)
    if z.type == "secondary":
        z.serial = 0   # until there is a copy
    z.master_key = _keep(z.name, body.tsig)
    db.add(z)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        keys.drop(z.master_key and z.master_key["secret_id"])
        raise HTTPException(409, "Zone already exists") from None
    access.publish_event("dns.zone.create", event(z, current))
    return zone_out(db, z)


def _keep(zone: str, key: TsigIn | None) -> dict | None:
    return {"name": key.name, "algorithm": key.algorithm, "secret_id": keys.keep(f"TSIG key of {zone}", key.secret)} if key else None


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
    old_secret = None
    if body.masters or "tsig" in body.model_fields_set:
        if z.type != "secondary":
            raise HTTPException(400, "only a secondary zone is copied from another server")
        z.masters = body.masters or z.masters
        if "tsig" in body.model_fields_set:
            old_secret, z.master_key = z.master_key and z.master_key["secret_id"], _keep(z.name, body.tsig)
        _again(db, z)
    if z.type == "primary" and (body.email or z.email, body.ttl or z.ttl) != (z.email, z.ttl):
        z.email, z.ttl = body.email or z.email, body.ttl or z.ttl
        bump(z)
    told = event(z, current, change=", ".join(sorted(body.model_fields_set)))
    db.commit()
    keys.drop(old_secret)
    access.publish_event("dns.zone.update", told)
    return zone_out(db, z)


@router.post("/zones/{ref}/verify", status_code=202)
def verify_zone(ref: str, current: Caller("zone:verify"), db: DB):
    """Look for the proof now, instead of at the next check."""
    z = zone_of(db, ref, current, write=True)
    z.proof_checked_at = None
    db.commit()
    return zone_out(db, z)


def _again(db, z: Zone) -> None:
    """Copy the zone now."""
    if f := db.get(ZoneContent, z.id):
        f.next_at = datetime.utcnow()


@router.post("/zones/{ref}/refresh", status_code=202)
def refresh_zone(ref: str, current: Caller("zone:refresh"), db: DB):
    """Ask the other server now whether a secondary zone has changed, instead of at the next time."""
    z = zone_of(db, ref, current, write=True)
    if z.type != "secondary":
        raise HTTPException(400, "only a secondary zone is copied from another server")
    _again(db, z)
    db.commit()
    return zone_out(db, z)


@router.delete("/zones/{ref}", status_code=204)
def delete_zone(ref: str, current: Caller("zone:delete"), db: DB):
    z = zone_of(db, ref, current, write=True)
    told = event(z, current)
    secrets = [z.key.secret_id if z.key else None, z.master_key and z.master_key["secret_id"], *db.scalars(select(Secondary.secret_id).where(Secondary.zone_id == z.id))]
    for part in (RecordSet, Secondary, Served, Transfer, Key, ZoneContent):
        db.execute(delete(part).where(part.zone_id == z.id))
    db.delete(z)
    db.commit()
    keys.drop(*secrets)
    access.publish_event("dns.zone.delete", told)


# ── zone files ─────────────────────────────────────────────────────────────────

@router.get("/zones/{ref}/export", response_class=PlainTextResponse)
def export_zone(ref: str, current: Caller("zone:export"), db: DB):
    """The zone as a file that BIND and other name servers read, with the records that the caller may see."""
    z = zone_of(db, ref, current)
    if z.type == "secondary":
        content = db.get(ZoneContent, z.id)
        if not content or content.serial is None:
            raise HTTPException(409, "there is no copy of the zone yet")
        return PlainTextResponse(content.content, media_type="text/dns")
    rows = [{"name": r.name, "type": r.type, "ttl": r.ttl, "records": r.records} for r in db.scalars(readable(select(RecordSet), z, current))]
    text = render_zone({"name": z.name, "ttl": z.ttl, "serial": z.serial}, rows, [f"{n}." for n in NAME_SERVERS], hostmaster_from_email(z.email))
    return PlainTextResponse(text, media_type="text/dns")


class ImportIn(BaseModel):
    zone_file: str = Field(max_length=MAX_TEXT)
    replace: bool = False   # also delete the records that are not in the file


@router.post("/zones/{ref}/import")
def import_zone(ref: str, body: ImportIn, current: Caller("zone:import"), db: DB):
    """All of a file or, when one line is wrong, nothing. A name and type in the file takes the place of the same in the zone."""
    z = own_records(zone_of(db, ref, current, write=True))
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
    tsig: bool = False   # with a key: whoever has it may copy the zone, and nobody else, whatever their address is

    @field_validator("address")
    @classmethod
    def _a(cls, v):
        ip = ipaddress.ip_address(v.strip())
        if ip.is_loopback or ip.is_unspecified or ip.is_multicast:
            raise ValueError("address not allowed")
        return str(ip)


@router.post("/zones/{ref}/secondaries", status_code=201)
def add_secondary(ref: str, body: SecondaryIn, current: Caller("secondary:create"), db: DB):
    """With `tsig` the answer has the key. Its secret is not shown again."""
    z = own_records(zone_of(db, ref, current, write=True))
    if z.scope != "public":
        raise HTTPException(400, "Internal zones cannot have secondaries")
    if db.scalar(select(Secondary).where(Secondary.zone_id == z.id, Secondary.address == body.address)):
        raise HTTPException(409, "Secondary already registered")
    s = Secondary(zone_id=z.id, address=body.address)
    secret = None
    if body.tsig:
        s.key_name, secret = keys.shared_key()
        s.secret_id = keys.keep(f"TSIG key of {z.name} for {s.address}", secret)
    db.add(s)
    bump(z)
    told = event(z, current, change=f"secondary {body.address}")
    db.commit()
    access.publish_event("dns.zone.update", told)
    return {**_secondary(s), **({"tsig": {"name": s.key_name, "algorithm": "hmac-sha256", "secret": secret}} if secret else {})}


def _secondary(s: Secondary) -> dict:
    return {"id": s.id, "zone_id": s.zone_id, "address": s.address, "key_name": s.key_name}


@router.get("/zones/{ref}/secondaries")
def list_secondaries(ref: str, current: Caller("secondary:list"), db: DB):
    z = zone_of(db, ref, current)
    return {"secondaries": [_secondary(s) for s in db.scalars(select(Secondary).where(Secondary.zone_id == z.id))]}


@router.delete("/zones/{ref}/secondaries/{sid}", status_code=204)
def delete_secondary(ref: str, sid: str, current: Caller("secondary:delete"), db: DB):
    z = zone_of(db, ref, current, write=True)
    s = db.get(Secondary, sid)
    if not s or s.zone_id != z.id:
        raise HTTPException(404, "Secondary not found")
    told = event(z, current, change=f"secondary {s.address}")
    secret_id = s.secret_id
    db.delete(s)
    bump(z)
    db.commit()
    keys.drop(secret_id)
    access.publish_event("dns.zone.update", told)
