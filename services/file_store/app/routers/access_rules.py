"""Access rules: who may mount a share. NFS-Ganesha checks them, and the security group of the share network follows them."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from shared.fs_validate import check_access
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from .. import peers
from ..access import CallerOrService, find
from ..db import DB
from ..models import AccessRule, Share

router = APIRouter()
MAX_RULES = 100   # of one share


class AccessIn(BaseModel):
    to: str
    level: str = "rw"


def out(r: AccessRule) -> dict:
    return {"id": r.id, "share_id": r.share_id, "to": r.to_cidr, "level": r.level}


@router.post("/shares/{ref}/access", status_code=201)
def add_access(ref: str, body: AccessIn, current: CallerOrService("access:create"), db: DB):
    s = find(db, Share, ref, current, write=True)
    if s.status == "deleting":
        raise HTTPException(409, "Share is being deleted")
    try:
        cidr, level = check_access(body.to, body.level)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if db.scalar(select(func.count()).select_from(AccessRule).where(AccessRule.share_id == s.id)) >= MAX_RULES:
        raise HTTPException(409, f"A share has at most {MAX_RULES} access rules: use a wider prefix")
    r, nid = AccessRule(share_id=s.id, to_cidr=cidr, level=level), s.share_network_id
    db.add(r)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Rule for this address already exists") from None
    made = out(r)
    db.commit()   # nothing is held while networking-api is asked
    peers.sync_port(nid)
    return made


@router.get("/shares/{ref}/access")
def list_access(ref: str, current: CallerOrService("access:list"), db: DB):
    s = find(db, Share, ref, current)
    return {"items": [out(r) for r in db.scalars(select(AccessRule).where(AccessRule.share_id == s.id).order_by(AccessRule.created_at))]}


@router.delete("/shares/{ref}/access/{rule:path}", status_code=204)
def delete_access(ref: str, rule: str, current: CallerOrService("access:delete"), db: DB):
    """`rule`: its id, or its address as it is listed."""
    s = find(db, Share, ref, current, write=True)
    r = db.scalar(select(AccessRule).where(AccessRule.share_id == s.id, (AccessRule.id == rule) | (AccessRule.to_cidr == (rule if "/" in rule else f"{rule}/32"))))
    if not r:
        raise HTTPException(404, "Rule not found")
    nid = s.share_network_id
    db.delete(r)
    db.commit()
    peers.sync_port(nid)
