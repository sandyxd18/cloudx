"""What cloudx-metadata-agent asks (metadata_mode = localport, see metadata_port.py)."""
import ipaddress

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


@router.get("/internal/ports/by-address", dependencies=[InternalAuth])
def port_by_address(network: str, ip: str, db: DB):
    """The one port of a VM that holds this address in this network; 404 for anything else."""
    held = or_(Port.ip_address == ip, Port.fixed_ip == ip, Port.ipv6_address == ip)
    ports = db.scalars(select(Port).where(Port.network_id == network, held, Port.device_id.is_not(None),
                                          Port.device_owner.is_distinct_from(META_OWNER)).limit(2)).all()
    if len(ports) != 1:
        raise HTTPException(status_code=404, detail="no port holds that address")
    return {"id": ports[0].id, "device_id": ports[0].device_id}
