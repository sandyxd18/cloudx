"""Signing a zone (DNSSEC). A worker does it, see files.py."""
from fastapi import APIRouter, HTTPException

from .. import access, keys
from ..access import Caller, bump, event, own_records, zone_of
from ..db import DB
from ..models import Key, ZoneContent
from ..names import zone_out

router = APIRouter()


@router.post("/zones/{ref}/dnssec", status_code=201)
def sign_zone(ref: str, current: Caller("dnssec:create"), db: DB):
    """Makes the zone's key. Others check the signatures once the zone's `ds` is at its registrar."""
    z = own_records(zone_of(db, ref, current, write=True))
    if z.scope != "public":
        raise HTTPException(400, "only a public zone can be signed: nobody could check an internal one")
    if z.key:
        raise HTTPException(409, "the zone is signed already")
    secret, public = keys.signing_key(z.name)
    secret_id = keys.keep(f"DNSSEC key of {z.name}", secret)
    try:
        db.add(Key(zone_id=z.id, secret_id=secret_id, **public))
        bump(z)
        told = event(z, current, change="dnssec on")
        db.commit()
    except Exception:
        keys.drop(secret_id)
        raise
    access.publish_event("dns.zone.update", told)
    db.refresh(z)
    return zone_out(db, z)


@router.delete("/zones/{ref}/dnssec", status_code=204)
def unsign_zone(ref: str, current: Caller("dnssec:delete"), db: DB):
    """While the DS is still at the registrar, or in the memory of others, nobody who checks signatures gets an answer any more."""
    z = zone_of(db, ref, current, write=True)
    key = db.get(Key, z.id)
    if not key:
        raise HTTPException(404, "the zone is not signed")
    secret_id, content = key.secret_id, db.get(ZoneContent, z.id)
    db.delete(key)
    if content:
        db.delete(content)
    bump(z)
    told = event(z, current, change="dnssec off")
    db.commit()
    keys.drop(secret_id)
    access.publish_event("dns.zone.update", told)
