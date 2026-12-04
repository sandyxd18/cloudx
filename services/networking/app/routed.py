"""Routed provider networks: a subnet bound to a segment, one L2 domain each; the physical network routes between them."""
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from .access import is_admin
from .models import Network, NetworkSegment, Subnet

LOCALNET_TYPES = ("flat", "vlan")


def bound_subnets(db: Session, network_id: str) -> list[Subnet]:
    return list(db.scalars(select(Subnet).where(Subnet.network_id == network_id, Subnet.segment_id.is_not(None))
                           .order_by(Subnet.created_at)).all())


def localnet_segments(db: Session, network_id: str) -> list[NetworkSegment]:
    return list(db.scalars(select(NetworkSegment).where(NetworkSegment.network_id == network_id,
                                                        NetworkSegment.network_type.in_(LOCALNET_TYPES))).all())


def check_subnet(db: Session, network: Network, segment_id: str | None, ip_version: int, current: dict) -> None:
    """HTTP error when the new subnet cannot be made on this network, bound to `segment_id` or (None) unbound."""
    if not segment_id:
        if bound_subnets(db, network.id):
            if ip_version != 4:
                raise HTTPException(status_code=400, detail="a network with segment-bound subnets takes no IPv6 subnet")
            raise HTTPException(status_code=409, detail="the subnets of this network are bound to segments; name one with segment_id")
        return
    if not is_admin(current):
        raise HTTPException(status_code=403, detail="admin role required to bind a subnet to a segment")
    segment = db.get(NetworkSegment, segment_id)
    if not segment or segment.network_id != network.id:
        raise HTTPException(status_code=404, detail="segment not found on this network")
    if segment.network_type not in LOCALNET_TYPES:
        raise HTTPException(status_code=400, detail="only a flat or vlan segment takes a subnet")
    if network.external:
        raise HTTPException(status_code=400, detail="a subnet of an external network cannot be bound to a segment")
    if ip_version != 4:
        raise HTTPException(status_code=400, detail="only an IPv4 subnet can be bound to a segment")
    subnets = db.scalars(select(Subnet).where(Subnet.network_id == network.id)).all()
    if any(not s.segment_id for s in subnets):
        raise HTTPException(status_code=409, detail="the network has subnets without a segment; its subnets are all bound or all unbound")
    if any(s.segment_id == segment.id for s in subnets):
        raise HTTPException(status_code=409, detail="the segment already has a subnet")
    physnets = [s.physical_network for s in localnet_segments(db, network.id)]
    if len(physnets) != len(set(physnets)):
        raise HTTPException(status_code=409, detail="the flat and vlan segments of a routed network must use different physical networks")


def check_new_segment(db: Session, network: Network, network_type: str, physical_network: str | None) -> None:
    """A node may carry only one localnet port of a routed network, so each segment needs its own physical network."""
    if network_type not in LOCALNET_TYPES or not bound_subnets(db, network.id):
        return
    if any(s.physical_network == physical_network for s in localnet_segments(db, network.id)):
        raise HTTPException(status_code=409, detail=f"this routed network already has a segment on physical network {physical_network}")
