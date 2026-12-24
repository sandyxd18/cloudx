"""Whose the name of a zone is, and which names a project can take."""
import os
from fnmatch import fnmatchcase

from fastapi import HTTPException
from shared.domain import sees_all
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import BASE, NAME_SERVERS
from .models import Blacklist, Zone


def _suffixes(text: str) -> tuple[str, ...]:
    return tuple(s for x in text.split(",") if (s := x.strip().lower().strip(".")))


# Names that nobody can own on the internet, so a zone there takes nothing from anybody.
PRIVATE_SUFFIXES = _suffixes(os.getenv("DNS_PRIVATE_SUFFIXES", "internal,lan,home.arpa,corp,home,private,intranet,local,localdomain,test"))
REVERSE = ("in-addr.arpa", "ip6.arpa")


def under(name: str, suffix: str) -> bool:
    return name == suffix or name.endswith("." + suffix)


def above(name: str) -> list[str]:
    """The names above a name, without the top level: a.b.example.com has b.example.com and example.com."""
    labels = name.split(".")
    return [".".join(labels[i:]) for i in range(1, len(labels) - 1)]


def proof_of(z: Zone, zones: dict[str, Zone]) -> str | None:
    """Why the name of a zone may be answered to all tenants, or None. The resolver serves every VM of the cloud, so without a
    reason a zone called like somebody else's domain would send them all to the wrong place.

    `zones`: by name, at least those above `z`. A zone below a proven one of the same project is proven with it."""
    if z.kind == "platform":
        return "platform"
    if any(z.name.endswith("." + s) for s in PRIVATE_SUFFIXES):
        return "private"
    if z.proof:
        return z.proof
    over = (zones.get(n) for n in above(z.name))
    return "parent" if any(p and p.kind == "user" and p.project_id and p.project_id == z.project_id and proof_of(p, {}) for p in over) else None


def is_reverse(z: Zone) -> bool:
    """A reverse zone that an admin made: only there the platform writes the names of floating IPs."""
    return z.kind == "user" and z.type == "primary" and z.proof == "admin" and any(under(z.name, r) for r in REVERSE)


def text_proof(z: Zone) -> dict:
    return {"txt_name": f"_cloudx.{z.name}", "txt_value": f"cloudx-zone={z.id}"}


def _iso(t) -> str | None:
    return t.isoformat() if t else None


def zone_view(z: Zone, zones: dict[str, Zone]) -> dict:
    proof = proof_of(z, zones)
    out = {"id": z.id, "name": z.name, "project_id": z.project_id, "kind": z.kind, "scope": z.scope, "email": z.email, "description": z.description,
           "ttl": z.ttl, "serial": z.serial, "status": z.status, "error": z.error, "proof": proof, "created_at": z.created_at.isoformat(),
           "name_servers": NAME_SERVERS if z.scope == "public" else [], "type": z.type, "dnssec": None}
    if z.key:
        out["dnssec"] = {"key_tag": z.key.tag, "ds": z.key.ds, "dnskey": f"257 3 13 {z.key.public_key}", "signed_until": _iso(z.file.expires_at if z.file else None)}
    if z.type == "secondary":
        out.update(masters=z.masters, tsig={k: z.master_key[k] for k in ("name", "algorithm")} if z.master_key else None, copied_at=_iso(z.file.made_at if z.file else None))
    if proof in (None, "legacy"):
        out["verification"] = {**({"name_server": NAME_SERVERS[0]} if z.scope == "public" else {}), **text_proof(z)}
    if proof is None and z.scope == "internal":
        out["status"] = "UNPROVEN"   # nobody serves it
    return out


def zone_out(db: Session, z: Zone) -> dict:
    return zone_view(z, {x.name: x for x in db.scalars(select(Zone).where(Zone.name.in_(above(z.name))))})


def check_name(db: Session, name: str, project_id: str, current: dict) -> None:
    """The names around a zone are part of what its owner has: below it one could take names over, above it all others."""
    if under(name, BASE):
        raise HTTPException(400, f"Names under {BASE} are reserved for the platform")
    if sees_all(current):
        return
    if under(BASE, name) or name in PRIVATE_SUFFIXES or any(under(name, r) for r in REVERSE) or any(fnmatchcase(name, p) for p in db.scalars(select(Blacklist.pattern))):
        raise HTTPException(403, f"only an admin can create the zone {name}")
    db.execute(select(Zone.id).where(Zone.name == BASE).with_for_update())   # one at a time: two new zones can be near each other
    near = select(Zone.id).where(Zone.kind == "user", Zone.project_id.is_distinct_from(project_id), Zone.name.in_(above(name)) | Zone.name.endswith("." + name, autoescape=True))
    if db.scalar(near.limit(1)):
        raise HTTPException(409, "a zone above or below this name belongs to another project; ask an admin")
