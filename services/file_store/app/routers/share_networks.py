"""Share networks: the address on a tenant network that shares are mounted from."""
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from .. import db as settings
from .. import nodes, peers
from ..access import Caller, find, project_of, rows
from ..db import DB
from ..models import Share, ShareNetwork

router = APIRouter()


class ShareNetworkIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    network_id: str
    subnet_id: str | None = None
    share_type: Literal["lvm", "ceph"] | None = None


class MoveIn(BaseModel):
    host: str | None = None   # None: any


class RenameIn(BaseModel):
    name: str = Field(min_length=1, max_length=255)


def out(n: ShareNetwork) -> dict:
    return {"id": n.id, "name": n.name, "project_id": n.project_id, "network_id": n.network_id, "subnet_id": n.subnet_id,
            "share_type": n.share_type, "ip": n.ip, "host": n.host, "status": n.status, "status_reason": n.status_reason, "created_at": n.created_at.isoformat()}


def _free_name(db, project_id: str, name: str) -> None:
    if db.scalar(select(func.count()).select_from(ShareNetwork).where(ShareNetwork.project_id == project_id, ShareNetwork.name == name)):
        raise HTTPException(409, "Share network name already exists")


@router.post("/share-networks", status_code=201)
def create_share_network(body: ShareNetworkIn, current: Caller("share-network:create"), db: DB):
    project = project_of(current)
    _free_name(db, project, body.name)
    kind = body.share_type or settings.DEFAULT_TYPE
    host = nodes.place(db, kind, peers.reach_of_new(body.network_id, body.subnet_id, current))
    n = ShareNetwork(name=body.name, project_id=project, share_type=kind, host=host, **peers.allocate(body.network_id, body.subnet_id, host, current))
    db.add(n)
    db.commit()
    return out(n)


@router.get("/share-networks")
def list_share_networks(current: Caller("share-network:list"), db: DB):
    return {"items": [out(n) for n in rows(db, ShareNetwork, current)]}


@router.get("/share-networks/{ref}")
def get_share_network(ref: str, current: Caller("share-network:show"), db: DB):
    return out(find(db, ShareNetwork, ref, current))


@router.patch("/share-networks/{ref}")
def rename_share_network(ref: str, body: RenameIn, current: Caller("share-network:update"), db: DB):
    n = find(db, ShareNetwork, ref, current, write=True)
    if body.name != n.name:
        _free_name(db, n.project_id, body.name)
    n.name = body.name
    db.commit()
    return out(n)


@router.post("/share-networks/{ref}/move", status_code=202)
def move_share_network(ref: str, body: MoveIn, current: Caller("share-network:move"), db: DB):
    """To another node, for maintenance. Its clients wait for some seconds."""
    n = find(db, ShareNetwork, ref, current, write=True)
    nodes.ask_to_move(db, n, body.host)
    return out(n)


@router.delete("/share-networks/{ref}", status_code=202)
def delete_share_network(ref: str, current: Caller("share-network:delete"), db: DB):
    n = find(db, ShareNetwork, ref, current, write=True)
    if db.scalar(select(func.count()).select_from(Share).where(Share.share_network_id == n.id)):
        raise HTTPException(409, "Share network still has shares")
    n.status, n.status_reason = "deleting", None
    db.commit()
    return out(n)
