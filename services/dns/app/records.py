"""What may be in a zone."""
from fastapi import HTTPException
from shared.dns_validate import check_record, normalize_name, problems
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import NAME_SERVERS
from .models import RecordSet, Zone


def relative(name: str, zone: str) -> str:
    """The name of a record in its zone. It may be given in full, with a dot at the end."""
    n = (name or "").strip().lower()
    if n.endswith("."):
        full = n[:-1]
        if full != zone and not full.endswith("." + zone):
            raise ValueError(f"{name[:80]} is not in the zone {zone}")
        n = "@" if full == zone else full.removesuffix("." + zone)
    return normalize_name(n)


def sets_of(db: Session, z: Zone) -> dict[tuple[str, str], list[str]]:
    return {(r.name, r.type): r.records for r in db.scalars(select(RecordSet).where(RecordSet.zone_id == z.id))}


def new_problems(z: Zone, before: dict, after: dict) -> list[str]:
    """Problems that a change makes. Those that are there already do not stand in its way."""
    own = tuple(f"{n}." for n in NAME_SERVERS)
    old = problems(z.name, before, own)
    return [p for p in problems(z.name, after, own) if p not in old]


def checked(db: Session, z: Zone, name: str, rtype: str, values: list[str], instead_of: RecordSet | None = None) -> tuple[str, str, list[str]]:
    """(name, type, values) as they are stored; 400 when BIND would not load the zone with them."""
    try:
        name, rtype = relative(name, z.name), rtype.strip().upper()
        data = check_record(rtype, name, values)
        before = sets_of(db, z)
        rest = {k: v for k, v in before.items() if not instead_of or instead_of.zone_id != z.id or k != (instead_of.name, instead_of.type)}
        if bad := new_problems(z, before, {**rest, (name, rtype): data}):
            raise ValueError("; ".join(bad))
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return name, rtype, data


def check_without(db: Session, z: Zone, r: RecordSet) -> None:
    before = sets_of(db, z)
    if bad := new_problems(z, before, {k: v for k, v in before.items() if k != (r.name, r.type)}):
        raise HTTPException(409, "; ".join(bad))


def record_out(r: RecordSet, z: Zone) -> dict:
    return {"id": r.id, "zone_id": r.zone_id, "zone_name": z.name, "name": r.name, "type": r.type, "ttl": r.ttl, "records": r.records,
            "description": r.description, "managed_by": r.managed_by, "status": z.status, "project_id": r.project_id}
