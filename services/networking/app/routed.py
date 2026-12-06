"""Routed provider networks: a subnet bound to a segment, one L2 domain each; the physical network routes between them."""
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ovn_cli
from .access import is_admin
from .config import log
from .ipam import allocate_fixed_ip
from .models import Network, NetworkSegment, Port, Subnet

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


# ── which node reaches which segment ─────────────────────────────────────────

def reach(db: Session, network_id: str) -> dict[str, Subnet]:
    """Short host name -> the subnet of the segment that node reaches, from the chassis' bridge mappings. A node that maps
    two of the network's physical networks is left out: OVN allows one localnet port of a switch per chassis."""
    table = ovn_cli._chassis_table()
    if not table:
        raise HTTPException(status_code=503, detail="cannot read the chassis from the OVN southbound database")
    segments = localnet_segments(db, network_id)
    subnets = {s.segment_id: s for s in bound_subnets(db, network_id)}
    result = {}
    for chassis in table:
        mapped = {m.split(":", 1)[0] for m in chassis["config"].get("ovn-bridge-mappings", "").split(",") if m}
        here = [s for s in segments if s.physical_network in mapped]
        if len(here) > 1:
            log.warning("%s maps %d segments of network %s and cannot be used for it", chassis["hostname"], len(here), network_id)
        elif here and here[0].id in subnets:
            result[chassis["hostname"].split(".")[0]] = subnets[here[0].id]
    return result


def port_subnet(db: Session, network: Network, named: Subnet | None, host: str | None) -> Subnet:
    """The subnet of a new port on a routed network: that of the segment `host` reaches, else the one named."""
    if not host:
        if not named:
            raise HTTPException(status_code=400, detail="this network is routed: name a subnet in fixed_ips (an administrator can name the host instead)")
        return named
    subnet = reach(db, network.id).get(host.split(".")[0])
    if not subnet:
        raise HTTPException(status_code=409, detail=f"host {host} does not reach a segment of network {network.name}")
    if named and named.id != subnet.id:
        raise HTTPException(status_code=409, detail=f"host {host} reaches the segment of subnet {subnet.name}, not of {named.name}")
    return subnet


def _has_free_address(db: Session, subnet: Subnet) -> bool:
    try:
        allocate_fixed_ip(db, subnet)   # writes nothing: the address is taken when a port stores it
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        return False
    return True


def segment_hosts(db: Session, network_ids: list[str], port_ids: list[str], subnet_ids: list[str] = ()) -> list[str] | None:
    """The hosts where a new port on each of these networks and subnets, and each of these ports, would work. None: none of
    them is routed, so any host will do. Unknown ids restrict nothing."""
    allowed: list[set[str]] = []
    for subnet_id in subnet_ids:
        subnet = db.get(Subnet, subnet_id)
        if subnet and subnet.segment_id:
            allowed.append({host for host, s in reach(db, subnet.network_id).items() if s.id == subnet.id})
    for network_id in network_ids:
        subnets = bound_subnets(db, network_id)
        if subnets:
            free = {s.id for s in subnets if _has_free_address(db, s)}
            allowed.append({host for host, s in reach(db, network_id).items() if s.id in free})
    for port_id in port_ids:
        port = db.get(Port, port_id)
        subnet = db.get(Subnet, port.subnet_id) if port and port.subnet_id else None
        if subnet and subnet.segment_id:
            allowed.append({host for host, s in reach(db, subnet.network_id).items() if s.id == subnet.id})
    return sorted(set.intersection(*allowed)) if allowed else None
