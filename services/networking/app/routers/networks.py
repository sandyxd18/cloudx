from typing import Annotated
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from shared import policy
from shared.auth_middleware import CurrentUser, UserOrInternal
from sqlalchemy import select

from .. import ovn_cli, port_dns, qos_ovn
from ..access import require_changeable, require_owned, scope
from ..db import DB
from ..quota import check_quota
from ..events import _actor, _publish_net_event
from ..ipam import allocation_bounds_for_network
from ..models import Network, NetworkSegment, Port, QosPolicy, RbacPolicy, Subnet, new_id
from ..ovn_cli import ensure_provider_ovn, external_network_defaults
from ..schemas import NetworkIn, NetworkUpdate
from ..serializers import get_by_ref, network_to_os_dict, obj_to_dict

router = APIRouter()


@router.post("/networks", status_code=201)
def create_network(payload: NetworkIn, current: Annotated[dict, Depends(policy.require("networking:network:create"))], db: DB):
    if payload.external and current.get("role") != "admin":
        raise HTTPException(status_code=403, detail="admin role required to create an external network")
    if get_by_ref(db, Network, payload.name, current=current):
        raise HTTPException(status_code=409, detail="network already exists")
    check_quota(db, current.get("project_id"), Network, "networks")
    provider_defaults = external_network_defaults(payload.name) if payload.external else {}
    allocation_start = provider_defaults.get("allocation_start")
    allocation_end = provider_defaults.get("allocation_end")
    if payload.external:
        allocation_start, allocation_end = allocation_bounds_for_network(provider_defaults["provider_cidr"], provider_defaults["gateway_ip"], allocation_start, allocation_end)
    network_id = new_id()
    network = Network(
        id=network_id,
        _ovn_name=f"net-{network_id}",
        name=payload.name,
        external=payload.external,
        provider=provider_defaults.get("provider", False),
        network_type="external" if payload.external else "geneve",
        physical_network=provider_defaults.get("physical_network"),
        bridge_mapping=provider_defaults.get("bridge_mapping"),
        provider_bridge=provider_defaults.get("provider_bridge"),
        provider_cidr=provider_defaults.get("provider_cidr"),
        gateway_ip=provider_defaults.get("gateway_ip"),
        allocation_start=allocation_start,
        allocation_end=allocation_end,
        project_id=current.get("project_id"),
        mtu=payload.mtu,
        dns_domain=payload.dns_domain,
    )
    if payload.external:
        ensure_provider_ovn(network.ovn_name, provider_defaults["physical_network"], provider_defaults["provider_bridge"])
    else:
        ovn_cli.ovn("--may-exist", "ls-add", network.ovn_name)
        ovn_cli.ovn("set", "logical_switch", network.ovn_name, "external_ids:cloudx=true")
    db.add(network)
    db.commit()
    db.refresh(network)
    _publish_net_event("network.create.end", {
        "network_id": network.id,
        "name":       network.name,
        "external":   network.external,
        **_actor({**current, "project_id": network.project_id or current.get("project_id")}),
    })
    return obj_to_dict(network)

@router.get("/networks")
def list_networks(current: CurrentUser, db: DB):
    q = scope(select(Network), Network, current).order_by(Network.created_at)
    return {"items": [network_to_os_dict(db, n, current) for n in db.scalars(q).all()]}

@router.get("/networks/{ref}")
def show_network(ref: str, current: UserOrInternal, db: DB):
    return network_to_os_dict(db, require_owned(current, db, Network, ref, "network"), current)

@router.patch("/networks/{ref}")
@router.put("/networks/{ref}")
def update_network(ref: str, payload: NetworkUpdate, current: Annotated[dict, Depends(policy.require("networking:network:update"))], db: DB, background: BackgroundTasks):
    network = require_changeable(current, db, Network, ref, "network")
    if "qos_policy_id" in payload.model_fields_set:  # null detaches, a missing field leaves it as it is
        policy = require_owned(current, db, QosPolicy, payload.qos_policy_id, "qos-policy") if payload.qos_policy_id else None
        network.qos_policy_id = policy.id if policy else None
        db.flush()
        qos_ovn.apply_network_qos(db, network)  # before the commit: when OVN refuses, the policy is not stored either
    if "dns_domain" in payload.model_fields_set and payload.dns_domain != network.dns_domain:
        old = port_dns.network_records(db, network)
        network.dns_domain = payload.dns_domain
        background.add_task(port_dns.replace, old, port_dns.network_records(db, network))   # one request per port: after the response
    db.commit()
    db.refresh(network)
    return network_to_os_dict(db, network, current)

@router.delete("/networks/{ref}")
def delete_network(ref: str, current: Annotated[dict, Depends(policy.require("networking:network:delete"))], db: DB):
    network = require_changeable(current, db, Network, ref, "network")
    # check before touching OVN: removing the logical switch and then failing on the database leaves them out of sync
    if db.scalar(select(Subnet.id).where(Subnet.network_id == network.id).limit(1)):
        raise HTTPException(status_code=409, detail="network still has subnets; delete them first")
    if db.scalar(select(Port.id).where(Port.network_id == network.id).limit(1)):
        raise HTTPException(status_code=409, detail="network still has ports; delete them first")
    ovn_cli._ovn_delete_dns(network.ovn_name)   # the row is not the switch's, it would stay behind
    ovn_cli.ovn("--if-exists", "ls-del", network.ovn_name)
    for segment in db.scalars(select(NetworkSegment).where(NetworkSegment.network_id == network.id)):
        db.delete(segment)  # SQLite does not cascade without foreign keys on; the localnet ports went with the switch
    for entry in db.scalars(select(RbacPolicy).where(RbacPolicy.object_type == "network", RbacPolicy.object_id == network.id)):
        db.delete(entry)
    db.delete(network)
    db.commit()
    return {"status": "deleted", "id": network.id, "name": network.name}
