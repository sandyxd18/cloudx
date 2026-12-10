from typing import Annotated
import ipaddress
import json

from fastapi import APIRouter, Depends, HTTPException
from shared import policy
from shared.auth_middleware import CurrentUser
from sqlalchemy import select

from .. import ovn_cli, qos_ovn
from ..config import METADATA_LINK_LOCAL, PROVIDER_HOST_IP_RAW, metadata_mode
from ..access import require_owned, scope
from ..db import DB
from ..quota import check_quota
from ..events import _actor, _publish_net_event
from ..ipam import allocate_external_ip, has_pool, router_external_ip, shared_router_ip, subnet_ip_with_prefix
from ..models import FloatingIP, Network, QosPolicy, Router, RouterInterface, Subnet, mac, new_id
from ..ovn_cli import ensure_router_gateway_ovn
from ..schemas import RouterGatewayIn, RouterIn, RouterInterfaceIn, RouterUpdate
from ..serializers import get_by_ref, network_mtu, obj_to_dict, router_to_os_dict

router = APIRouter()


def _gateway_address(db, router: Router, network: Network) -> str | None:
    """The address the router takes on `network` for its gateway: the one it has there already (set-gateway again changes
    nothing), else a free one of the pool; a network without a pool keeps the shared address (see ipam.shared_router_ip)."""
    if router.external_network_id == network.id:
        return router_external_ip(db, router)
    if not has_pool(db, network):
        return shared_router_ip(db, network)
    return allocate_external_ip(db, network, "addresses for a router gateway")


def _snat(router_name: str, router_ip: str, port_ip: str) -> None:
    cidr = str(ipaddress.ip_interface(port_ip).network)
    ovn_cli.ovn("--may-exist", "lr-nat-add", router_name, "snat", router_ip, cidr, check=False)
    ovn_cli.exempt_metadata_from_nat(router_name)


@router.post("/routers", status_code=201)
def create_router(payload: RouterIn, current: Annotated[dict, Depends(policy.require("networking:router:create"))], db: DB):
    if get_by_ref(db, Router, payload.name, current=current):
        raise HTTPException(status_code=409, detail="router already exists")
    check_quota(db, current.get("project_id"), Router, "routers")
    router_id = new_id()
    router = Router(id=router_id, _ovn_name=f"router-{router_id}", name=payload.name, project_id=current.get("project_id"))
    ovn_cli.ovn("--may-exist", "lr-add", router.ovn_name)
    ovn_cli.ovn("set", "logical_router", router.ovn_name, "external_ids:cloudx=true")
    db.add(router)
    db.commit()
    db.refresh(router)
    _publish_net_event("network.router.create", {"router_id": router.id, "name": router.name, **_actor(current)})
    return obj_to_dict(router)

@router.patch("/routers/{ref}")
@router.put("/routers/{ref}")
def update_router(ref: str, payload: RouterUpdate, current: Annotated[dict, Depends(policy.require("networking:router:update"))], db: DB):
    router = require_owned(current, db, Router, ref, "router")
    if "qos_policy_id" in payload.model_fields_set:  # null detaches, a missing field leaves it as it is
        policy = require_owned(current, db, QosPolicy, payload.qos_policy_id, "qos-policy") if payload.qos_policy_id else None
        router.qos_policy_id = policy.id if policy else None
        qos_ovn.apply_router_qos(db, router)  # before the commit: when OVN refuses, the policy is not stored either
    if payload.routes is not None:
        nets = [ipaddress.ip_network(s.cidr, strict=False) for s in db.scalars(
            select(Subnet).join(RouterInterface, RouterInterface.subnet_id == Subnet.id)
            .where(RouterInterface.router_id == router.id))]
        gw = db.get(Network, router.external_network_id) if router.external_network_id else None
        if gw and gw.provider_cidr:
            nets.append(ipaddress.ip_network(gw.provider_cidr, strict=False))
        for r in payload.routes:  # like Neutron: the next hop must be directly reachable from the router
            if not any(ipaddress.ip_address(r.nexthop) in n for n in nets):
                raise HTTPException(status_code=400, detail=f"nexthop {r.nexthop} is not in a subnet connected to the router")
        old = {(r["destination"], r["nexthop"]) for r in json.loads(router.routes or "[]")}
        new = {(r.destination, r.nexthop) for r in payload.routes}
        for dest, hop in old - new:
            ovn_cli.ovn("--if-exists", "lr-route-del", router.ovn_name, dest, hop)
        for dest, hop in new - old:
            ovn_cli.ovn("--may-exist", "lr-route-add", router.ovn_name, dest, hop)
        router.routes = json.dumps([r.model_dump() for r in payload.routes]) if payload.routes else None
    db.commit()
    db.refresh(router)
    return router_to_os_dict(db, router, current)


@router.get("/routers")
def list_routers(current: CurrentUser, db: DB):
    return {"items": [router_to_os_dict(db, r, current) for r in db.scalars(scope(select(Router), Router, current).order_by(Router.created_at)).all()]}

@router.get("/routers/{ref}")
def show_router(ref: str, current: CurrentUser, db: DB):
    return router_to_os_dict(db, require_owned(current, db, Router, ref, "router"), current)

@router.delete("/routers/{ref}")
def delete_router(ref: str, current: Annotated[dict, Depends(policy.require("networking:router:delete"))], db: DB):
    router = require_owned(current, db, Router, ref, "router")
    qos_ovn.clear_router_qos(db, router)  # its rows hang on the external switch, which the router's removal does not touch

    # ── 1. Remove all router interfaces (lrp + lsp) from OVN and DB ──────────
    interfaces = db.scalars(
        select(RouterInterface).where(RouterInterface.router_id == router.id)
    ).all()
    for iface in interfaces:
        ovn_cli.ovn("--if-exists", "lsp-del", iface.switch_port_name)
        ovn_cli.ovn("--if-exists", "lrp-del", iface.router_port_name)
        db.delete(iface)
    db.flush()  # apply interface deletes before router delete

    # ── 2. Remove the logical router from OVN (also removes its gateway port) ─
    ovn_cli.ovn("--if-exists", "lr-del", router.ovn_name)

    # ── 3. Delete router record ───────────────────────────────────────────────
    db.delete(router)
    db.commit()
    _publish_net_event("network.router.delete", {"router_id": router.id, "name": router.name, **_actor(current)})
    return {"status": "deleted", "id": router.id, "name": router.name}

@router.post("/routers/{ref}/gateway")
def set_router_gateway(ref: str, payload: RouterGatewayIn, current: Annotated[dict, Depends(policy.require("networking:router:set-gateway"))], db: DB):
    network_ref = payload.resolved_network
    if not network_ref:
        raise HTTPException(status_code=422, detail="'external_network' field is required")
    router = require_owned(current, db, Router, ref, "router")
    network = require_owned(current, db, Network, network_ref, "network")
    if not network.external:
        raise HTTPException(status_code=400, detail="router gateway requires an external network")
    router_ip = _gateway_address(db, router, network)
    ensure_router_gateway_ovn(router, network, router_ip)
    if router.external_network_id != network.id:
        router.external_ip = router_ip if has_pool(db, network) else None
    router.external_network_id = network.id
    if router.qos_policy_id:
        qos_ovn.apply_router_qos(db, router)  # the limit of the gateway address starts with the gateway
    db.commit()
    db.refresh(router)
    for i in db.scalars(select(RouterInterface).where(RouterInterface.router_id == router.id)).all():
        _snat(router.ovn_name, router_ip, i.ip_address)
    ovn_cli.ovn("set", "logical_router", router.ovn_name, f"external_ids:external_network={network.ovn_name}")
    return {"router": router.name, "external_network": network.name, "status": "ACTIVE"}

@router.delete("/routers/{ref}/gateway")
def clear_router_gateway(ref: str, current: CurrentUser, db: DB):
    router = require_owned(current, db, Router, ref, "router")
    network = db.get(Network, router.external_network_id) if router.external_network_id else None
    if not network:
        raise HTTPException(status_code=400, detail="router has no external gateway")
    if db.scalar(select(FloatingIP.id).where(FloatingIP.router_id == router.id).limit(1)):
        raise HTTPException(status_code=409, detail="floating IPs are associated through this router; disassociate them first")
    qos_ovn.clear_router_qos(db, router)  # its rows hang on the external switch; the policy stays for the next gateway
    lrp, lsp = ovn_cli.router_external_port_names(router.ovn_name)
    # every snat row of a router is one of its subnets going out through the gateway; ovn-nbctl matches an snat
    # row by its logical ip, so the gateway address would match none of them
    ovn_cli.ovn("--if-exists", "lr-nat-del", router.ovn_name, "snat", check=False)
    ovn_cli.ovn("--if-exists", "lr-route-del", router.ovn_name, "0.0.0.0/0", check=False)
    ovn_cli.ovn("--if-exists", "lsp-del", lsp)
    ovn_cli.ovn("--if-exists", "lrp-del", lrp)
    ovn_cli.ovn("--if-exists", "remove", "logical_router", router.ovn_name, "external_ids", "external_network", check=False)
    router.external_network_id = None
    router.external_ip = None   # back to the pool
    db.commit()
    return {"router": router.name, "external_network": None, "status": "DOWN"}

@router.post("/routers/{ref}/interfaces", status_code=201)
def add_router_interface(ref: str, payload: RouterInterfaceIn, current: Annotated[dict, Depends(policy.require("networking:router:add-interface"))], db: DB):
    router = require_owned(current, db, Router, ref, "router")
    subnet = require_owned(current, db, Subnet, payload.subnet, "subnet")
    network = db.get(Network, subnet.network_id)
    if subnet.segment_id:
        raise HTTPException(status_code=409, detail="a segment-bound subnet is routed by the physical network, not by a CloudX router")
    existing = db.scalar(select(RouterInterface).where(RouterInterface.router_id == router.id, RouterInterface.subnet_id == subnet.id))
    if existing:
        raise HTTPException(status_code=409, detail="router interface already exists")
    if not (subnet.gateway_ip or subnet.gateway):
        # an IPv6 subnet may be made without one; the router port's address is the gateway, and "/64" is no address
        raise HTTPException(status_code=400, detail=f"subnet {subnet.name} has no gateway_ip, and a router port takes its address from it; subnets cannot be edited, so create the subnet again with --gateway")
    lrp = f"lrp-{router.ovn_name}-{subnet.id}"   # by id: OVN has one namespace, a subnet's name is unique in its project only
    lsp = f"lsp-{router.ovn_name}-{subnet.id}"
    port_mac = mac()
    port_ip = subnet_ip_with_prefix(subnet)
    ovn_cli.ovn("--may-exist", "lrp-add", router.ovn_name, lrp, port_mac, port_ip)
    ovn_cli.ovn("set", "logical_router_port", lrp, "external_ids:cloudx=true")
    ovn_cli.ensure_router_port_ra(lrp, subnet, network_mtu(network))
    ovn_cli.ovn("--may-exist", "lsp-add", network.ovn_name, lsp)
    ovn_cli.ovn("set", "logical_switch_port", lsp, "external_ids:cloudx=true")
    ovn_cli.ovn("lsp-set-type", lsp, "router")
    ovn_cli.ovn("lsp-set-addresses", lsp, "router")
    ovn_cli.ovn("lsp-set-options", lsp, f"router-port={lrp}")
    iface = RouterInterface(router_id=router.id, subnet_id=subnet.id, router_port_name=lrp, switch_port_name=lsp, mac_address=port_mac, ip_address=port_ip)
    db.add(iface)
    db.commit()
    db.refresh(iface)
    from .routing import sync_peering_routes
    sync_peering_routes(db, router)
    if router.external_network_id:
        _snat(router.ovn_name, router_external_ip(db, router), port_ip)
    # Add OVN static route for metadata service (169.254.169.254 → host)
    # Requires PROVIDER_HOST_IP to be set so OVN knows the nexthop.
    # On the host, iptables redirects :80 to metadata-proxy (default :8776).
    # With metadata_mode = localport the guests have a route to the metadata port of their network instead.
    if PROVIDER_HOST_IP_RAW and metadata_mode() != "localport":
        ovn_cli.ovn("--may-exist", "lr-route-add", router.ovn_name,
            f"{METADATA_LINK_LOCAL}/32", PROVIDER_HOST_IP_RAW, check=False)
        print(f"metadata route: {METADATA_LINK_LOCAL}/32 → {PROVIDER_HOST_IP_RAW} on {router.name}", flush=True)
    return obj_to_dict(iface)

@router.delete("/routers/{ref}/interfaces/{subnet_ref}")
def remove_router_interface(ref: str, subnet_ref: str, current: Annotated[dict, Depends(policy.require("networking:router:remove-interface"))], db: DB):
    router = require_owned(current, db, Router, ref, "router")
    subnet = require_owned(current, db, Subnet, subnet_ref, "subnet")
    iface = db.scalar(select(RouterInterface).where(RouterInterface.router_id == router.id, RouterInterface.subnet_id == subnet.id))
    if not iface:
        raise HTTPException(status_code=404, detail="router interface not found")
    network = db.get(Network, subnet.network_id)
    # Remove peering routes for this subnet on peered routers
    from .routing import delete_peering_routes_for_subnet
    delete_peering_routes_for_subnet(db, router, subnet)
    ovn_cli.ovn("--if-exists", "lsp-del", iface.switch_port_name)
    ovn_cli.ovn("--if-exists", "lrp-del", iface.router_port_name)
    if router.external_network_id:   # the subnet no longer goes out through the gateway (snat rows match by logical ip)
        cidr = str(ipaddress.ip_interface(iface.ip_address).network)
        ovn_cli.ovn("--if-exists", "lr-nat-del", router.ovn_name, "snat", cidr, check=False)
    db.delete(iface)
    db.commit()
    return {"status": "deleted", "router": router.name, "subnet": subnet.name, "network": network.name}
