"""The nodes that hold shares, for the operator, and the types of shares that they offer."""
import json
from collections import Counter

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select

from .. import db as settings
from .. import nodes
from ..access import Caller
from ..db import DB
from ..models import Node, ShareNetwork

router = APIRouter()
ABOUT = {"lvm": "The disks are on one node. Its shares wait for that node when it is down.",
         "ceph": "The disks are in Ceph. Its shares go on on another node when theirs is down."}


class NodeIn(BaseModel):
    enabled: bool


def out(n: Node, used: int) -> dict:
    return {"host": n.host, "status": "up" if nodes.up(n) else "silent", "enabled": n.enabled, "room_gb": json.loads(n.room), "protocols": n.protocols.split(","), "share_networks": used,
            "last_seen": n.last_seen.isoformat()}


@router.get("/share-types")
def list_share_types(current: Caller("share-type:list"), db: DB):
    there: dict[str, set] = {}
    for n in db.scalars(select(Node).where(Node.enabled)):
        for t in json.loads(n.room) if nodes.up(n) else ():
            there.setdefault(t, set()).update(n.protocols.split(","))
    return {"items": [{"name": t, "default": t == settings.DEFAULT_TYPE, "available": t in there, "protocols": sorted(there.get(t, ())), "description": ABOUT[t]} for t in settings.TYPES]}


@router.get("/nodes")
def list_nodes(current: Caller("node:list"), db: DB):
    used = Counter(dict(db.execute(select(ShareNetwork.host, func.count()).group_by(ShareNetwork.host)).all()))
    return {"items": [out(n, used[n.host]) for n in db.scalars(select(Node).order_by(Node.host))]}


@router.patch("/nodes/{host}")
def update_node(host: str, body: NodeIn, current: Caller("node:update"), db: DB):
    """Disabled: nothing new comes to it. What it has stays, until it is moved."""
    n = db.get(Node, host, with_for_update=True)
    if not n:
        raise HTTPException(404, "file store node not found")
    n.enabled = body.enabled
    db.commit()
    return out(n, db.scalar(select(func.count()).select_from(ShareNetwork).where(ShareNetwork.host == host)))
