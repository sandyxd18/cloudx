"""Records: by id, or by name and type."""
from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field
from shared.dns_validate import TTL_MAX, TTL_MIN
from shared.domain import visible_projects
from sqlalchemy import String, cast, select

from .. import access
from ..access import Caller, bump, check_quota, event, own_records, project_of, zone_of
from ..db import DB
from ..models import RecordSet, Zone
from ..records import check_without, checked, record_out, relative

router = APIRouter()


class RecordSetUpdate(BaseModel):
    """A ttl or description that is null is taken away, and one that is not named stays."""
    records: list[str]
    ttl: int | None = Field(default=None, ge=TTL_MIN, le=TTL_MAX)
    description: str | None = Field(default=None, max_length=255)


class RecordSetIn(RecordSetUpdate):
    name: str
    type: str


def readable(q, z: Zone, current: dict):
    """The records of a zone that the caller may see, in order."""
    q = q.where(RecordSet.zone_id == z.id).order_by(RecordSet.name, RecordSet.type)
    ids = visible_projects(current)
    if z.kind == "platform" and ids is not None:   # names and private addresses of all projects are in there
        q = q.where(RecordSet.project_id.in_(ids) | RecordSet.managed_by.like("platform:%"))
    return q


def _find(db, z: Zone, name: str, rtype: str) -> RecordSet | None:
    try:
        name = relative(name, z.name)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return db.scalar(select(RecordSet).where(RecordSet.zone_id == z.id, RecordSet.name == name, RecordSet.type == rtype.upper()))


def _found(r: RecordSet | None, z: Zone, change: bool = False) -> RecordSet:
    if not r or r.zone_id != z.id:
        raise HTTPException(404, "Recordset not found")
    if change and r.managed_by:
        raise HTTPException(409, f"Recordset is managed by {r.managed_by}")
    return r


def _create(db, z: Zone, name: str, rtype: str, body: RecordSetUpdate, current: dict) -> dict:
    name, rtype, data = checked(db, z, name, rtype, body.records)
    check_quota(db, z.project_id, "recordsets", RecordSet, (RecordSet.managed_by.is_(None),))
    r = RecordSet(zone_id=z.id, project_id=z.project_id, name=name, type=rtype, records=data, ttl=body.ttl, description=body.description)
    db.add(r)
    bump(z)
    told = event(z, current, change=f"{name} {rtype}")
    db.commit()
    access.publish_event("dns.zone.update", told)
    return record_out(r, z)


def _update(db, z: Zone, r: RecordSet, body: RecordSetUpdate, current: dict) -> dict:
    _, _, data = checked(db, z, r.name, r.type, body.records, instead_of=r)
    ttl = body.ttl if "ttl" in body.model_fields_set else r.ttl
    if "description" in body.model_fields_set:
        r.description = body.description
    changed = (data, ttl) != (r.records, r.ttl)
    if changed:
        r.records, r.ttl = data, ttl
        bump(z)
    told = event(z, current, change=f"{r.name} {r.type}")
    db.commit()
    if changed:
        access.publish_event("dns.zone.update", told)
    return record_out(r, z)


def _delete(db, z: Zone, r: RecordSet, current: dict) -> None:
    check_without(db, z, r)
    told = event(z, current, change=f"{r.name} {r.type}")
    db.delete(r)
    bump(z)
    db.commit()
    access.publish_event("dns.zone.update", told)


@router.post("/zones/{ref}/recordsets", status_code=201)
def create_recordset(ref: str, body: RecordSetIn, current: Caller("recordset:create"), db: DB):
    z = own_records(zone_of(db, ref, current, write=True))
    if _find(db, z, body.name, body.type):
        raise HTTPException(409, "Recordset already exists")
    return _create(db, z, body.name, body.type, body, current)


@router.get("/zones/{ref}/recordsets")
def list_recordsets(ref: str, current: Caller("recordset:list"), db: DB):
    z = zone_of(db, ref, current)
    return {"recordsets": [record_out(r, z) for r in db.scalars(readable(select(RecordSet), z, current))]}


@router.get("/recordsets")
def search_recordsets(current: Caller("recordset:list"), db: DB, q: str = "", type: str = "", limit: int = 200):
    """The records whose full name, value or description has the text `q`, in all zones that the caller sees."""
    limit = min(max(limit, 1), 1000)
    ids = visible_projects(current)
    query = select(RecordSet, Zone).join(Zone, Zone.id == RecordSet.zone_id).order_by(Zone.name, RecordSet.name, RecordSet.type)
    if ids is not None:
        ids = ids or [project_of(current)]
        query = query.where(RecordSet.project_id.in_(ids), (Zone.kind == "platform") | Zone.project_id.in_(ids))
    if type:
        query = query.where(RecordSet.type == type.upper())
    if q := q.strip().lower():
        full = RecordSet.name + "." + Zone.name
        query = query.where(full.contains(q, autoescape=True) | cast(RecordSet.records, String).icontains(q, autoescape=True)
                            | RecordSet.description.icontains(q, autoescape=True) | ((RecordSet.name == "@") & Zone.name.contains(q, autoescape=True)))
    rows = db.execute(query.limit(limit + 1)).all()
    return {"recordsets": [record_out(r, z) for r, z in rows[:limit]], "truncated": len(rows) > limit}


@router.get("/zones/{ref}/recordsets/{rid}")
def get_recordset(ref: str, rid: str, current: Caller("recordset:list"), db: DB):
    z = zone_of(db, ref, current)
    return record_out(_found(db.scalar(readable(select(RecordSet).where(RecordSet.id == rid), z, current)), z), z)


@router.put("/zones/{ref}/recordsets/{rid}")
def update_recordset(ref: str, rid: str, body: RecordSetUpdate, current: Caller("recordset:update"), db: DB):
    z = own_records(zone_of(db, ref, current, write=True))
    return _update(db, z, _found(db.get(RecordSet, rid), z, change=True), body, current)


@router.delete("/zones/{ref}/recordsets/{rid}", status_code=204)
def delete_recordset(ref: str, rid: str, current: Caller("recordset:delete"), db: DB):
    z = own_records(zone_of(db, ref, current, write=True))
    _delete(db, z, _found(db.get(RecordSet, rid), z, change=True), current)


@router.get("/zones/{ref}/recordsets/{name}/{rtype}")
def get_named(ref: str, name: str, rtype: str, current: Caller("recordset:list"), db: DB):
    z = zone_of(db, ref, current)
    r = _find(db, z, name, rtype)
    return record_out(_found(r and db.scalar(readable(select(RecordSet).where(RecordSet.id == r.id), z, current)), z), z)


@router.put("/zones/{ref}/recordsets/{name}/{rtype}", status_code=200)
def set_named(ref: str, name: str, rtype: str, body: RecordSetUpdate, current: Caller("recordset:update"), db: DB, response: Response):
    """Make the record, or change the one that is there."""
    z = own_records(zone_of(db, ref, current, write=True))
    r = _find(db, z, name, rtype)
    if r:
        return _update(db, z, _found(r, z, change=True), body, current)
    response.status_code = 201
    return _create(db, z, name, rtype, body, current)


@router.delete("/zones/{ref}/recordsets/{name}/{rtype}", status_code=204)
def delete_named(ref: str, name: str, rtype: str, current: Caller("recordset:delete"), db: DB):
    z = own_records(zone_of(db, ref, current, write=True))
    _delete(db, z, _found(_find(db, z, name, rtype), z, change=True), current)
