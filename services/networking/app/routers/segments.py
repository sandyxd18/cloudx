from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from shared.auth_middleware import CurrentUser, InternalAuth
from sqlalchemy import select

from .. import routed
from .. import segments as seg
from ..access import is_admin
from ..db import DB
from ..models import Network, NetworkSegment, Subnet
from ..schemas import SegmentIn, SegmentUpdate
from ..serializers import get_by_ref

router = APIRouter()


def _admin(current: dict) -> None:
    if not is_admin(current):
        raise HTTPException(status_code=403, detail="admin role required for network segments")


def _segment(db, current: dict, ref: str) -> NetworkSegment:
    item = get_by_ref(db, NetworkSegment, ref, current=current)   # an id, or a name used by one segment (409 if more)
    if not item:
        raise HTTPException(status_code=404, detail="segment not found")
    return item


@router.get("/internal/segment-hosts", dependencies=[InternalAuth])
def segment_hosts(db: DB, network: Annotated[list[str] | None, Query()] = None, port: Annotated[list[str] | None, Query()] = None,
                  subnet: Annotated[list[str] | None, Query()] = None):
    """For compute-api, container-api and load-balancer-api: where a server or service with these networks and subnets (new
    ports) and ports may run; null when none is routed."""
    return {"hosts": routed.segment_hosts(db, network or [], port or [], subnet or [])}


@router.post("/segments", status_code=201)
def create_segment(payload: SegmentIn, current: CurrentUser, db: DB):
    _admin(current)
    network = get_by_ref(db, Network, payload.network, current=current)
    if not network:
        raise HTTPException(status_code=404, detail="network not found")
    seg.check_fields(payload.network_type, payload.physical_network, payload.segmentation_id)
    seg.check_free(db, payload.network_type, payload.physical_network, payload.segmentation_id)
    routed.check_new_segment(db, network, payload.network_type, payload.physical_network)
    item = NetworkSegment(name=payload.name, network_id=network.id, network_type=payload.network_type,
                          physical_network=payload.physical_network, segmentation_id=payload.segmentation_id)
    db.add(item)
    db.flush()                       # the id names the OVN port; when OVN refuses, nothing is stored
    seg.create_port(network, item)
    db.commit()
    db.refresh(item)
    return seg.segment_dict(item)


@router.get("/segments")
def list_segments(current: CurrentUser, db: DB, network: str | None = None):
    _admin(current)
    q = select(NetworkSegment).order_by(NetworkSegment.created_at)
    if network:
        found = get_by_ref(db, Network, network, current=current)
        q = q.where(NetworkSegment.network_id == (found.id if found else None))
    return {"segments": [seg.segment_dict(s) for s in db.scalars(q).all()]}


@router.get("/segments/{segment_id}")
def show_segment(segment_id: str, current: CurrentUser, db: DB):
    _admin(current)
    return seg.segment_dict(_segment(db, current, segment_id))


@router.put("/segments/{segment_id}")
@router.patch("/segments/{segment_id}")
def update_segment(segment_id: str, payload: SegmentUpdate, current: CurrentUser, db: DB):
    _admin(current)
    item = _segment(db, current, segment_id)
    if payload.name is not None:
        item.name = payload.name
    db.commit()
    return seg.segment_dict(item)


@router.delete("/segments/{segment_id}")
def delete_segment(segment_id: str, current: CurrentUser, db: DB):
    _admin(current)
    item = _segment(db, current, segment_id)
    if db.scalar(select(Subnet.id).where(Subnet.segment_id == item.id).limit(1)):
        raise HTTPException(status_code=409, detail="a subnet is bound to this segment; delete it first")
    network = db.get(Network, item.network_id)
    if network:
        seg.delete_port(network, item)
    db.delete(item)
    db.commit()
    return {"status": "deleted", "id": item.id}
