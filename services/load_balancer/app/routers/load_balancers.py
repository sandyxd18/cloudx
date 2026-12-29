"""Load balancers."""
import logging

import requests
from fastapi import APIRouter, HTTPException, Response
from shared import catalog, dns_names
from shared.events import about
from sqlalchemy import select

from .. import apply, nodes, peers, quota, state
from ..access import Caller, Service, changes, lb_of, project_of, save, visible
from ..db import DB
from ..models import PAIR, SINGLE, CheckPort, LoadBalancer, now
from ..schemas import LoadBalancerIn, LoadBalancerUpdate

router = APIRouter()
log = logging.getLogger("load-balancer-api")


def _register(lb: LoadBalancer) -> None:
    if lb.vip_floating_ip:
        dns_names.register(f"load_balancer:{lb.id}", lb.project_id, dns_names.lb_fqdn(lb.name, lb.id, dns_names.base()), "A", [lb.vip_floating_ip])


NOT_TWO = "ACTIVE_STANDBY needs two enabled compute nodes with keepalived and a live lb-worker of this version, that both reach the network"


def _host(db, payload: LoadBalancerIn, current: dict) -> str:
    """The node of an ALB, before its address: on a routed network it decides the VIP's subnet."""
    try:
        reach = peers.segment_hosts(payload.vip_network_id, payload.vip_subnet_id, current)
    except (requests.RequestException, catalog.CatalogError, KeyError) as exc:
        if (no := peers.refused(exc)) is not None:
            raise no from None
        raise HTTPException(503, f"cannot ask networking which nodes reach the network: {exc}") from None
    first = nodes.pick(db, reach=reach, standby=True) if payload.topology != SINGLE else None
    if payload.topology == PAIR and not (first and nodes.pick(db, {first}, reach, standby=True)):
        raise HTTPException(409, NOT_TWO)
    if host := first or nodes.pick(db, reach=reach):
        return host
    if reach is not None:
        raise HTTPException(409, "no enabled compute node with a live lb-worker reaches a segment of this routed network")
    raise HTTPException(503, "no enabled compute node to run the ALB on")


def _floating_ip(db, lb: LoadBalancer, network: str, current: dict) -> None:
    try:
        fip = peers.net("POST", "/floating-ips", caller=current, json={"external_network": network})
        lb.vip_floating_ip_id, lb.vip_floating_ip = fip["id"], fip["floating_ip_address"]
        db.commit()   # whatever comes: it is deleted with the load balancer
        peers.net("POST", f"/floating-ips/{fip['id']}/associate", json={"port": lb.vip_port_id})
    except (requests.RequestException, catalog.CatalogError, KeyError) as exc:
        raise peers.refused(exc) or HTTPException(502, f"no floating IP: {peers.reason(exc)}") from None


def _pair(db, lb: LoadBalancer, must: bool) -> None:
    db.flush()
    try:
        if not nodes.pair(db, lb) and must:
            raise HTTPException(409, NOT_TWO)
    except (requests.RequestException, catalog.CatalogError) as exc:
        raise HTTPException(503, f"cannot ask networking which nodes reach the network: {peers.reason(exc)}") from None


@router.post("/load-balancers", status_code=201)
def create_load_balancer(payload: LoadBalancerIn, current: Service("load-balancer:create"), db: DB):
    project_id = project_of(current)
    if not project_id:
        raise HTTPException(403, "use a token of a project")
    host = _host(db, payload, current) if payload.lb_type == "ALB" else None
    quota.check_load_balancers(db, project_id)
    lb = LoadBalancer(name=payload.name, project_id=project_id, lb_type=payload.lb_type, vip_network_id=payload.vip_network_id, host=host,
                      provisioning_status="PENDING_CREATE", revision=1, applied_revision=0, network_revision=0, managed_security_group=True)
    db.add(lb)
    db.commit()   # it counts from here on
    lb_id = lb.id
    try:
        vip = peers.allocate_vip(payload.vip_network_id, payload.vip_subnet_id, current, host)
        lb.vip_address, lb.vip_mac, lb.vip_switch, lb.vip_prefix, lb.vip_gateway = vip["ip"], vip["mac_address"], vip["switch"], vip["prefix"], vip["gateway"]
        lb.vip_port_id, lb.vip_port_name = vip["id"], vip.get("logical_port_name") or vip["name"]
        lb.vip_network_id = vip.get("network_id") or payload.vip_network_id
        db.commit()   # whatever comes: the address is given back with the load balancer
        if lb.lb_type == "ALB" and payload.topology != SINGLE:
            _pair(db, lb, must=payload.topology == PAIR)
        db.commit()
        if payload.floating_network:
            _floating_ip(db, lb, payload.floating_network, current)
    except Exception:   # all or nothing. What does not let go now is deleted by the controller
        db.rollback()
        lb.provisioning_status, lb.delete_requested_at = "PENDING_DELETE", now()
        db.commit()
        apply.one(lb_id, gone=True)
        raise
    _register(lb)
    peers.publish_event("load_balancer.create", {"id": lb_id, "name": lb.name, "lb_type": lb.lb_type, **about(project_id, current)})
    db.commit()
    apply.one(lb_id)
    db.expire_all()
    return state.lb_view(lb)


@router.get("/load-balancers")
def list_load_balancers(current: Service("load-balancer:list"), db: DB, name: str | None = None):
    rows = select(LoadBalancer).where(visible(current)).order_by(LoadBalancer.created_at, LoadBalancer.id)
    return {"load_balancers": [state.lb_view(r) for r in db.scalars(rows.where(LoadBalancer.name == name) if name else rows)]}


@router.get("/load-balancers/{ref}")
def show_load_balancer(ref: str, current: Service("load-balancer:show"), db: DB):
    lb = lb_of(db, current, ref)
    # from these it looks whether the members are there: their security groups have to let them in
    return {**state.lb_view(lb), "check_addresses": sorted(db.scalars(select(CheckPort.address).where(CheckPort.load_balancer_id == lb.id)))}


@router.put("/load-balancers/{ref}")
def update_load_balancer(ref: str, payload: LoadBalancerUpdate, current: Caller("load-balancer:update"), db: DB):
    given = changes(payload, "name", "managed_security_group", "topology")
    lb = lb_of(db, current, ref, change=True)
    if given.get("managed_security_group") and lb.lb_type == "NLB":
        raise HTTPException(400, "the security groups of its members decide who reaches an NLB")
    topology = given.pop("topology", lb.topology)
    if topology != lb.topology:
        if lb.lb_type == "NLB":
            raise HTTPException(400, "an NLB runs on every node")
        if topology == PAIR and not (lb.managed_security_group or given.get("managed_security_group")):
            raise HTTPException(409, "ACTIVE_STANDBY needs managed_security_group: the two sides have to reach each other")
        if topology == PAIR:
            _pair(db, lb, must=True)
        lb.topology = topology
    renamed = "name" in given and given["name"] != lb.name
    for field, value in given.items():
        setattr(lb, field, value)
    save(db, lb, current)
    if renamed:
        _register(lb)
    return state.lb_view(lb)


@router.get("/load-balancers/{ref}/stats")
def load_balancer_statistics(ref: str, current: Service("load-balancer:stats"), db: DB):
    return state.statistics(db, lb_of(db, current, ref))


@router.post("/load-balancers/{ref}/failover", status_code=202)
def failover_load_balancer(ref: str, current: Caller("load-balancer:failover"), db: DB):
    """Move an ALB off its node: the standby takes the address, or a SINGLE one starts on another node."""
    lb = lb_of(db, current, ref, change=True)
    try:
        nodes.failover(db, lb)
    except (requests.RequestException, catalog.CatalogError) as exc:
        raise HTTPException(503, peers.reason(exc)) from None
    db.expire_all()
    return state.lb_view(lb)


@router.delete("/load-balancers/{ref}")
def delete_load_balancer(ref: str, current: Service("load-balancer:delete"), db: DB, response: Response):
    """`deleted` when nothing is left of it, `deleting` while its node still stops it or something did not answer."""
    lb = lb_of(db, current, ref)
    lb = db.get(LoadBalancer, lb.id, with_for_update=True, populate_existing=True)
    if not lb:
        raise HTTPException(404, "load balancer not found")
    if not lb.vip_port_id and lb.provisioning_status == "PENDING_CREATE":
        raise HTTPException(409, "the load balancer is still being created")
    if lb.provisioning_status != "PENDING_DELETE":
        lb.provisioning_status, lb.operating_status, lb.status_reason = "PENDING_DELETE", "OFFLINE", None
        lb.delete_requested_at, lb.deleted_by = now(), about(lb.project_id, current)
    lb_id = lb.id
    db.commit()
    done = apply.one(lb_id)
    response.status_code = 200 if done else 202
    return {"status": "deleted" if done else "deleting", "id": lb_id}
