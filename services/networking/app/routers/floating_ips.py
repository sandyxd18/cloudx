from typing import Annotated
import uuid

from fastapi import APIRouter, Depends, HTTPException
from shared.events import about
from shared import dns_names
from shared import policy
from shared.auth_middleware import UserOrInternal, require_user_or_internal
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import ovn_cli, port_forwards, qos_ovn
from ..access import own, require_owned, scope
from ..db import DB
from ..quota import check_quota
from ..events import _publish_net_event
from ..ipam import allocate_floating_ip, check_external_address, find_router_for_fip, resolve_association_port
from ..models import FloatingIP, Network, Port, QosPolicy, Router
from ..ovn_cli import nat_rule_args
from ..router_nat import announce
from ..schemas import FloatingIPAssociateIn, FloatingIPIn, FloatingIPUpdate
from ..serializers import (
    fip_to_os_dict,
    get_by_ref,
    obj_to_dict,
    require_floating_ip,
)

router = APIRouter()


def _dns(fip: FloatingIP) -> None:
    for r in dns_names.fip_records({"id": fip.id, "project_id": fip.project_id, "floating_ip_address": fip.floating_ip, "ptr": fip.ptr}, dns_names.base()):
        dns_names.register(r["owner"], r["project_id"], r["fqdn"], r["type"], r["records"], r["scope"])


def _detach(db: Session, fip: FloatingIP) -> None:
    """Take the floating IP's NAT row (and its QoS rows, which need the router) away and clear the association."""
    if not fip.port_id and port_forwards.rules(db, fip):
        return   # it has no server, and its router is that of the rules
    qos_ovn.clear_fip_qos(db, fip)  # while the router is still known: the rows hang on its external switch
    router = db.get(Router, fip.router_id) if fip.router_id else None
    if router and fip.floating_ip:
        ovn_cli.ovn("--if-exists", "lr-nat-del", router.ovn_name, "dnat_and_snat", fip.floating_ip, check=False)
    fip.fixed_port_id = fip.port_id = fip.fixed_ip_address = fip.server_id = fip.router_id = None
    fip.status = "DOWN"
    if router:
        announce(db, router)


def _attach(db: Session, current: dict, fip: FloatingIP, port: Port, router_ref: str | None = None) -> None:
    fixed_ip = port.fixed_ip or port.ip_address
    if not fixed_ip:
        raise HTTPException(status_code=400, detail="port has no fixed IP")
    if port_forwards.rules(db, fip):
        raise HTTPException(status_code=409, detail="the floating IP has port forwarding rules; delete them first, or use another one")
    router = find_router_for_fip(db, current, port, fip.external_network_id, router_ref)
    _detach(db, fip)   # a move: OVN takes one row per external IP on a router, and the old router must not keep one
    ovn_cli.ovn(*nat_rule_args(router.ovn_name, fip.floating_ip, fixed_ip))
    ovn_cli.exempt_metadata_from_nat(router.ovn_name)
    fip.fixed_port_id = fip.port_id = port.id
    fip.fixed_ip_address = fixed_ip
    fip.server_id = port.device_id
    fip.router_id = router.id
    fip.status = "ACTIVE"
    announce(db, router)
    if fip.qos_policy_id:
        qos_ovn.apply_fip_qos(db, fip)


@router.post("/floating-ips", status_code=201)
def create_floating_ip(payload: FloatingIPIn, current: Annotated[dict, Depends(policy.require("networking:floating-ip:create", require_user_or_internal))], db: DB):
    if payload.name and get_by_ref(db, FloatingIP, payload.name, current=current):
        raise HTTPException(status_code=409, detail="floating-ip already exists")
    check_quota(db, current.get("project_id"), FloatingIP, "floating_ips")
    ext_net_ref = payload.external_network or payload.network
    external_network = require_owned(current, db, Network, ext_net_ref, "network") if ext_net_ref else None
    if external_network and not external_network.external:
        raise HTTPException(status_code=400, detail="floating IP network must be external")
    if not external_network:   # without it nothing says whose address this is, or that it is free
        raise HTTPException(status_code=400, detail="external_network is required")
    if payload.floating_ip:
        floating_ip = check_external_address(db, external_network, payload.floating_ip)
    else:
        floating_ip = allocate_floating_ip(db, external_network)
    name = payload.name or f"fip-{floating_ip.replace('.', '-')}"
    if get_by_ref(db, FloatingIP, name, current=current):
        if payload.name:
            raise HTTPException(status_code=409, detail="floating-ip already exists")
        name = f"fip-{floating_ip.replace('.', '-')}-{uuid.uuid4().hex[:4]}"
    port = require_owned(current, db, Port, payload.fixed_port, "port") if payload.fixed_port else None
    fip = FloatingIP(
        name=name,
        floating_ip=floating_ip,
        floating_ip_address=floating_ip,
        external_network_id=external_network.id,
        status="DOWN",
        project_id=current.get("project_id"),
    )
    if port:
        _attach(db, current, fip, port)
    db.add(fip)
    db.commit()
    db.refresh(fip)
    _publish_net_event("network.floating_ip.create", {
        "floating_ip_id": fip.id, "floating_ip": floating_ip, **about(fip.project_id, current)})
    _dns(fip)
    return obj_to_dict(fip)

@router.get("/floating-ips")
def list_floating_ips(current: UserOrInternal, db: DB):
    return {"items": [fip_to_os_dict(db, f, current) for f in db.scalars(scope(select(FloatingIP), FloatingIP, current).order_by(FloatingIP.created_at)).all()]}

@router.get("/floating-ips/{ref}")
def show_floating_ip(ref: str, current: UserOrInternal, db: DB):
    return fip_to_os_dict(db, own(current, require_floating_ip(db, ref, current), "floating-ip"), current)

@router.patch("/floating-ips/{ref}")
@router.put("/floating-ips/{ref}")
def update_floating_ip(ref: str, payload: FloatingIPUpdate, current: UserOrInternal, db: DB):
    fip = own(current, require_floating_ip(db, ref, current), "floating-ip")
    if "qos_policy_id" in payload.model_fields_set:  # null detaches, a missing field leaves it as it is
        policy = require_owned(current, db, QosPolicy, payload.qos_policy_id, "qos-policy") if payload.qos_policy_id else None
        fip.qos_policy_id = policy.id if policy else None
        qos_ovn.apply_fip_qos(db, fip)  # before the commit: when OVN refuses, the policy is not stored either
    if "ptr" in payload.model_fields_set:
        fip.ptr = payload.ptr
    db.commit()
    db.refresh(fip)
    if "ptr" in payload.model_fields_set:
        _dns(fip)
    return fip_to_os_dict(db, fip, current)

@router.post("/floating-ips/{ref}/associate")
def associate_floating_ip(ref: str, payload: FloatingIPAssociateIn, current: Annotated[dict, Depends(policy.require("networking:floating-ip:associate", require_user_or_internal))], db: DB):
    fip = own(current, require_floating_ip(db, ref, current), "floating-ip")
    port = resolve_association_port(db, current, payload)
    _attach(db, current, fip, port, payload.router)
    db.commit()
    db.refresh(fip)
    _publish_net_event("network.floating_ip.associate", {
        "floating_ip_id": fip.id, "floating_ip": fip.floating_ip, "port_id": port.id,
        "server_id": fip.server_id, **about(fip.project_id, current)})
    return fip_to_os_dict(db, fip, current)

@router.post("/floating-ips/{ref}/disassociate")
def disassociate_floating_ip(ref: str, current: UserOrInternal, db: DB):
    fip = own(current, require_floating_ip(db, ref, current), "floating-ip")
    old_server_id = fip.server_id
    _detach(db, fip)
    db.commit()
    db.refresh(fip)
    _publish_net_event("network.floating_ip.disassociate", {
        "floating_ip_id": fip.id, "floating_ip": fip.floating_ip,
        "server_id": old_server_id, **about(fip.project_id, current)})
    return fip_to_os_dict(db, fip)

@router.delete("/floating-ips/{ref}")
def delete_floating_ip(ref: str, current: Annotated[dict, Depends(policy.require("networking:floating-ip:delete", require_user_or_internal))], db: DB):
    fip = own(current, require_floating_ip(db, ref, current), "floating-ip")
    port_forwards.drop(db, fip)
    _detach(db, fip)
    db.delete(fip)
    db.commit()
    for kind in ("floating_ip", "floating_ip_ptr"):
        dns_names.unregister(f"{kind}:{fip.id}")
    _publish_net_event("network.floating_ip.delete", {
        "floating_ip_id": fip.id, "floating_ip": fip.floating_ip, **about(fip.project_id, current)})
    return {"status": "deleted", "id": fip.id, "name": fip.name}
