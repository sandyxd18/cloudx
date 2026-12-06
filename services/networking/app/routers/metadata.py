"""What the metadata proxies ask: cloudx-metadata-agent (metadata_mode = localport, see metadata_port.py) and, for
by-address, the router-mode proxy too."""
import ipaddress
import json

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from shared.auth_middleware import InternalAuth
from sqlalchemy import or_, select

from ..db import DB
from ..metadata_port import META_OWNER
from ..models import Port, Subnet

router = APIRouter()


class BoundPorts(BaseModel):
    ports: list[str] = []


@router.post("/internal/metadata/networks", dependencies=[InternalAuth])
def metadata_networks(payload: BoundPorts, db: DB):
    """The metadata ports of the networks the given logical ports (the iface-ids bound on one compute node) are on."""
    names = [name for name in payload.ports if name]
    if not names:
        return {"items": []}
    bound = or_(Port.logical_port_name.in_(names), Port.logical_port_name.is_(None) & Port.name.in_(names))
    networks = select(Port.network_id).where(bound, Port.device_owner.is_distinct_from(META_OWNER))
    items = []
    for meta in db.scalars(select(Port).where(Port.device_owner == META_OWNER, Port.network_id.in_(networks))
                           .order_by(Port.network_id)):
        subnet = db.get(Subnet, meta.subnet_id) if meta.subnet_id else None
        if subnet is None or not meta.ip_address:
            continue
        items.append({"network_id": meta.network_id, "name": meta.ovn_name, "mac": meta.mac_address,
                      "ip": meta.ip_address, "prefixlen": ipaddress.ip_network(subnet.cidr, strict=False).prefixlen})
    return {"items": items}


def _covers(pairs: str | None, address) -> bool:
    for pair in json.loads(pairs or "[]"):
        try:
            if address in ipaddress.ip_network(pair.get("ip_address", ""), strict=False):
                return True
        except ValueError:
            continue
    return False


@router.get("/internal/ports/by-address", dependencies=[InternalAuth])
def ports_by_address(ip: str, db: DB, network: str | None = None):
    """The ports that may have sent from this address: those holding it, and those with an allowed address pair covering
    it when it lies in a subnet of their network (a wide pair does not reach into other networks). In the given network,
    or in every network (router mode does not know the guest's). Metadata ports are left out; compute then names the one
    live server that has one of them. 404 when there is none."""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        raise HTTPException(status_code=404, detail="no port holds that address")
    scoped = (lambda q: q.where(Port.network_id == network)) if network else (lambda q: q)
    not_meta = Port.device_owner.is_distinct_from(META_OWNER)
    held = or_(Port.ip_address == ip, Port.fixed_ip == ip, Port.ipv6_address == ip)
    found = {p.id: p for p in db.scalars(scoped(select(Port).where(held, not_meta)))}
    with_pairs = db.scalars(scoped(select(Port).where(not_meta, Port.allowed_address_pairs.is_not(None),
                                                      Port.allowed_address_pairs != "[]")))
    in_subnet: dict[str, bool] = {}
    for port in with_pairs:
        if port.id in found or not _covers(port.allowed_address_pairs, address):
            continue
        if port.network_id not in in_subnet:
            in_subnet[port.network_id] = any(
                address in ipaddress.ip_network(s.cidr, strict=False)
                for s in db.scalars(select(Subnet).where(Subnet.network_id == port.network_id)) if s.cidr)
        if in_subnet[port.network_id]:
            found[port.id] = port
    if not found:
        raise HTTPException(status_code=404, detail="no port holds that address")
    return {"ports": sorted(found)}
