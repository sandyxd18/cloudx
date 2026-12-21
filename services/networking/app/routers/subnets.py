from typing import Annotated
import ipaddress
import os

from fastapi import APIRouter, Depends, HTTPException
from shared import policy
from shared.auth_middleware import CurrentUser, UserOrInternal
from sqlalchemy import select

from .. import ovn_cli, routed
from ..access import require_changeable, require_owned, scope
from ..db import DB
from ..config import log, metadata_mode
from ..ipam import AUTO_ADDRESS_MODES
from ..metadata_port import META_OWNER, ensure_metadata_port, metadata_subnets, remove_metadata_port
from ..quota import check_quota
from ..models import Network, Port, RouterInterface, Subnet, SubnetPool
from ..pools import allocate, pool_ip_version
from ..ovn_cli import _ensure_dhcpv6_options, dhcp_options_args
from ..router_nat import sync_snat_of_gateways_on
from ..schemas import SubnetIn
from ..serializers import get_by_ref, network_mtu, obj_to_dict, subnet_to_os_dict

router = APIRouter()


def default_nameservers(ip_version: int) -> list[str]:
    """DNS for a subnet created without one: the platform resolver (it answers internal names and forwards the
    rest) when `dns_resolver_address` is set, else the upstream resolvers, so an install without the DNS service
    still resolves names. IPv6 gets none."""
    if ip_version != 4:
        return []
    resolver = os.getenv("DNS_RESOLVER_ADDRESS", "").strip()
    if resolver:
        return [resolver]
    return [x.strip() for x in os.getenv("DNS_UPSTREAM", "").split(",") if x.strip()]


@router.post("/subnets", status_code=201)
def create_subnet(payload: SubnetIn, current: Annotated[dict, Depends(policy.require("networking:subnet:create"))], db: DB):
    if get_by_ref(db, Subnet, payload.name, current=current):
        raise HTTPException(status_code=409, detail="subnet already exists")
    check_quota(db, current.get("project_id"), Subnet, "subnets")
    network = require_changeable(current, db, Network, payload.network, "network")
    ip_version = payload.ip_version
    pool = None
    if payload.subnetpool_id:
        pool = require_owned(current, db, SubnetPool, payload.subnetpool_id, "subnet pool")
        ip_version = pool_ip_version(pool)
        if "ip_version" in payload.model_fields_set and payload.ip_version != ip_version:
            raise HTTPException(status_code=400, detail=f"the subnet pool is IPv{ip_version}")
        payload = payload.model_copy(update={"cidr": allocate(db, pool, payload.cidr, payload.prefixlen), "ip_version": ip_version})
    elif not payload.cidr:
        raise HTTPException(status_code=400, detail="cidr or subnetpool_id is required")
    gateway = payload.gateway_ip or payload.gateway
    if pool and not gateway and ip_version == 4:
        gateway = str(next(ipaddress.ip_network(payload.cidr).hosts()))  # a subnet cut from a pool gets its first host

    # Validate CIDR version matches requested ip_version
    try:
        cidr_net = ipaddress.ip_network(payload.cidr, strict=False)
        if cidr_net.version != ip_version:
            raise ValueError(f"CIDR {payload.cidr} is IPv{cidr_net.version} but ip_version={ip_version}")
        if ip_version == 6 and payload.ipv6_address_mode in AUTO_ADDRESS_MODES and cidr_net.prefixlen != 64:
            raise ValueError(f"ipv6_address_mode {payload.ipv6_address_mode} needs a /64 prefix: the guest builds a 64-bit "
                             f"interface id, and {payload.cidr} is a /{cidr_net.prefixlen}")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not gateway and ip_version != 6:
        # an IPv6 subnet may have none: without a router there is no gateway, and hosts learn routers from RAs
        raise HTTPException(status_code=400, detail="gateway_ip or gateway is required")

    try:
        cidr = ipaddress.ip_network(payload.cidr, strict=False)
        if gateway:
            gateway_ip = ipaddress.ip_address(gateway)
            if gateway_ip not in cidr:
                raise ValueError(f"gateway {gateway} is outside subnet {payload.cidr}")
        allocation_start = ipaddress.ip_address(payload.allocation_start) if payload.allocation_start else None
        allocation_end = ipaddress.ip_address(payload.allocation_end) if payload.allocation_end else None
        if allocation_start and allocation_start not in cidr:
            raise ValueError("allocation_start is outside subnet")
        if allocation_end and allocation_end not in cidr:
            raise ValueError("allocation_end is outside subnet")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    nameservers = payload.dns_nameservers or default_nameservers(ip_version)
    dns = ",".join(nameservers)
    dhcp_id = None
    routed.check_subnet(db, network, payload.segment_id, ip_version, current)

    if payload.enable_dhcp:
        if ip_version == 4:
            dhcp_id = ovn_cli.ovn(*dhcp_options_args(payload.cidr, gateway, nameservers, mtu=network_mtu(network))) if gateway else None
        elif ip_version == 6:
            # IPv6: set up DHCPv6 options or RA mode in OVN
            dhcp_id = _ensure_dhcpv6_options(payload.cidr, payload.ipv6_ra_mode, payload.ipv6_address_mode, nameservers)

    subnet = Subnet(
        name=payload.name,
        network_id=network.id,
        cidr=payload.cidr,
        gateway=gateway or "",
        gateway_ip=gateway,
        allocation_start=str(allocation_start) if allocation_start else None,
        allocation_end=str(allocation_end) if allocation_end else None,
        dns_nameservers=dns or None,
        dhcp_options_id=dhcp_id,
        enable_dhcp=payload.enable_dhcp,
        ovn_dhcp_options_uuid=dhcp_id,
        ip_version=ip_version,
        ipv6_ra_mode=payload.ipv6_ra_mode,
        ipv6_address_mode=payload.ipv6_address_mode,
        subnetpool_id=pool.id if pool else None,
        segment_id=payload.segment_id,
        project_id=current.get("project_id"),
    )
    db.add(subnet)
    if network.external:
        network.provider_cidr = payload.cidr
        network.gateway_ip = gateway or network.gateway_ip
        if allocation_start:
            network.allocation_start = str(allocation_start)
        if allocation_end:
            network.allocation_end = str(allocation_end)
    db.commit()
    sync_snat_of_gateways_on(db, network)
    db.refresh(subnet)
    if metadata_mode() == "localport" and any(s.id == subnet.id for s in metadata_subnets(db, network)):
        try:
            ensure_metadata_port(db, network, subnet)
        except Exception as exc:   # the subnet is made either way; the next start of networking-api makes the port
            db.rollback()
            log.warning("metadata port for subnet %s not made: %s", subnet.id, exc)
    return obj_to_dict(subnet)

@router.get("/subnets")
def list_subnets(current: CurrentUser, db: DB):
    return {"items": [subnet_to_os_dict(db, s, current) for s in db.scalars(scope(select(Subnet), Subnet, current).order_by(Subnet.created_at)).all()]}

@router.get("/subnets/{ref}")
def show_subnet(ref: str, current: UserOrInternal, db: DB):
    return subnet_to_os_dict(db, require_owned(current, db, Subnet, ref, "subnet"), current)

@router.delete("/subnets/{ref}")
def delete_subnet(ref: str, current: Annotated[dict, Depends(policy.require("networking:subnet:delete"))], db: DB):
    subnet = require_owned(current, db, Subnet, ref, "subnet")
    if db.scalar(select(Port.id).where(Port.subnet_id == subnet.id, Port.device_owner.is_distinct_from(META_OWNER)).limit(1)):
        raise HTTPException(status_code=409, detail="subnet still has ports; delete them first")
    if db.scalar(select(RouterInterface.id).where(RouterInterface.subnet_id == subnet.id).limit(1)):
        raise HTTPException(status_code=409, detail="subnet is attached to a router; detach it first")
    subnet_id, subnet_name = subnet.id, subnet.name
    remove_metadata_port(db, subnet)
    if subnet.ovn_dhcp_options_uuid or subnet.dhcp_options_id:
        ovn_cli.ovn("--if-exists", "destroy", "DHCP_Options", subnet.ovn_dhcp_options_uuid or subnet.dhcp_options_id, check=False)
    network = db.get(Network, subnet.network_id)
    db.delete(subnet)
    db.commit()
    sync_snat_of_gateways_on(db, network)
    return {"status": "deleted", "id": subnet_id, "name": subnet_name}
