"""Brings a load balancer to where it runs, and says whether it is there.

Every change adds one to `revision` in the same transaction and calls `one`. An NLB is there once OVN has it, an ALB once lb-worker says
so (`report`); both need networking-api for their address (`network_revision`). What fails is stored with its reason, and the controller
calls `one` again until it works. A load balancer that is deleted keeps its row until nothing of it is left.
"""
import logging
import os
from datetime import timedelta

from shared import dns_names
from shared.events import about
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from . import keys, peers, state
from .db import SessionLocal, turn
from .drivers import ovn_l4
from .models import (CheckPort, HealthMonitor, L7Policy, L7Rule, LBAgentHost, LBCertificate, Listener, LoadBalancer, Member, Pool, now)

log = logging.getLogger("load-balancer-api")
HOST_TIMEOUT = int(os.getenv("LB_FAILOVER_TIMEOUT", "30"))   # seconds without a word from lb-worker
GIVE_UP = 60                                                 # seconds that a delete waits for a node that does answer


def changed(lb: LoadBalancer) -> None:
    """Before the commit of any change of what runs."""
    lb.revision += 1
    lb.status_reason = None
    if lb.provisioning_status != "PENDING_CREATE":
        lb.provisioning_status = "PENDING_UPDATE"


def _settle(lb: LoadBalancer, error: str | None = None) -> None:
    """The status after something was heard about it."""
    if lb.provisioning_status == "PENDING_DELETE":
        lb.status_reason = error
    elif error:
        if lb.provisioning_status != "ERROR":
            peers.publish_event("load_balancer.error", {"id": lb.id, "name": lb.name, "reason": error, **about(lb.project_id, None)})
        lb.provisioning_status, lb.status_reason = "ERROR", error[:500]
    elif min(lb.applied_revision, lb.network_revision) >= lb.revision:
        lb.provisioning_status, lb.status_reason = "ACTIVE", None
        if lb.lb_type == "NLB" or lb.host:
            lb.operating_status = "ONLINE"


def _locked(db: Session, lb_id: str) -> LoadBalancer | None:
    return db.get(LoadBalancer, lb_id, with_for_update=True, populate_existing=True)


def one(lb_id: str, ovn: ovn_l4.Ovn | None = None, ports: dict | None = None, gone: bool = False) -> bool:
    """Do what is left to do for one load balancer. `ovn` and `ports`, read a moment ago for many of them, save reading them again when
    nothing differs. `gone`: its node does not run it any more. False: another process is at it, or it failed; the controller comes back."""
    with turn(lb_id) as mine:
        if not mine:
            return False
        with SessionLocal() as db:
            lb = db.get(LoadBalancer, lb_id)
            if not lb:
                return True
            deleting, revision = lb.provisioning_status == "PENDING_DELETE", lb.revision
            if not deleting and not lb.vip_port_id:
                return False   # the request that makes it is still at the address
            try:
                if deleting:
                    return _remove(db, lb, gone)
                _nlb(db, lb, ovn, ports) if lb.lb_type == "NLB" else _alb(db, lb)
                error = None
            except Exception as exc:
                db.rollback()
                error = peers.reason(exc)
                log.warning("load balancer %s: %s", lb_id, error)
            if not (lb := _locked(db, lb_id)):
                return True
            if not error:
                lb.network_revision = max(lb.network_revision, revision)
                if lb.lb_type == "NLB":
                    lb.applied_revision = max(lb.applied_revision, revision)
            if not error or lb.revision == revision:   # a newer change has its own turn
                _settle(lb, error)
            db.commit()
            return not error


# ── NLB: networking-api and OVN ───────────────────────────────────────────────

def _nlb(db: Session, lb: LoadBalancer, ovn: ovn_l4.Ovn | None, ports: dict | None) -> None:
    view = state.lb_view(lb)
    if ovn and ports is not None:
        tree = state.tree(db, lb, ports)
        db.commit()   # nothing of the database is held while others are asked
        if ovn.is_leg(view["vip_port_name"]) and not _missing_sources(tree) and not ovn_l4.differs(view, tree, ovn):
            return
        db.refresh(lb)
    ports = peers.ports_by_ip()
    _vip_call(lb.vip_port_id, "router-leg")
    tree = state.tree(db, lb, ports)
    if missing := _missing_sources(tree):
        for subnet_id, network_id in missing.items():
            _make_source(db, lb, subnet_id, network_id)
        tree = state.tree(db, lb, ports)
    db.commit()
    ovn_l4.apply(view, tree)
    _drop_sources(db, lb.id, {m["subnet_id"] for m in _checked(tree)})


def _checked(tree: list[dict]) -> list[dict]:
    return [m for ls in tree for p in ls["pools"] if (p["health_monitor"] or {}).get("type") in ("TCP", "UDP") for m in p["members"] if m["port_name"] and m["subnet_id"]]


def _missing_sources(tree: list[dict]) -> dict[str, str]:
    return {m["subnet_id"]: m["network_id"] for m in _checked(tree) if not m["check_from"]}


def _make_source(db: Session, lb: LoadBalancer, subnet_id: str, network_id: str) -> None:
    """An address on the members' subnet from which OVN checks them."""
    me, name = peers.as_project(lb.project_id), f"lb-check-{lb.id}-{subnet_id}"
    try:
        port = peers.net("POST", "/ports", caller=me, json={"name": name, "network": network_id, "device_owner": peers.OWNER, "device_id": lb.id,
                                                            "fixed_ips": [{"subnet_id": subnet_id}]})
    except Exception as exc:
        no = peers.refused(exc)
        if no is None or no.status_code != 409:
            raise
        port = peers.net("GET", f"/ports/{name}", caller=me)   # made, but this service stopped before it wrote that down
    db.add(CheckPort(port_id=port["id"], load_balancer_id=lb.id, subnet_id=subnet_id, address=port["fixed_ips"][0]["ip_address"]))
    db.commit()


def _drop_sources(db: Session, lb_id: str, needed: set[str]) -> None:
    for source in db.scalars(select(CheckPort).where(CheckPort.load_balancer_id == lb_id)).all():
        if source.subnet_id not in needed:
            peers.remove(f"/ports/{source.port_id}")
            db.delete(source)
            db.commit()


def _vip_call(port_id: str, what: str, body: dict | None = None) -> None:
    try:
        peers.net("PUT", f"/internal/ports/{port_id}/{what}", json=body)
    except Exception as exc:
        no = peers.refused(exc)
        if no is None or no.detail != "Not Found":
            raise
        log.warning("networking-api is older than this service: the address of port %s is as it was made", port_id)   # during an upgrade


# ── ALB: networking-api, and what lb-worker says ──────────────────────────────

def _alb(db: Session, lb: LoadBalancer) -> None:
    if lb.network_revision >= lb.revision:
        return
    host, port, managed = db.get(LBAgentHost, lb.host), lb.vip_port_id, lb.managed_security_group
    everybody = "::/0" if ":" in lb.vip_address else "0.0.0.0/0"
    rules = [{"protocol": "tcp", "port": ls.protocol_port, "remote_ip_prefix": cidr}
             for ls in db.scalars(select(Listener).where(Listener.load_balancer_id == lb.id)) for cidr in ls.allowed_cidrs or [everybody]]
    chassis = host.chassis if host else None
    db.commit()
    _vip_call(port, "chassis", {"chassis": chassis})
    if managed:
        _vip_call(port, "ingress", {"rules": rules})


def reported(host: str, applied: dict, running: list[str]) -> None:
    """What lb-worker on `host` runs."""
    with SessionLocal() as db:
        for lb_id, what in applied.items():
            lb = _locked(db, lb_id)
            if lb and lb.host == host and lb.lb_type == "ALB" and what.revision >= (lb.revision if what.error else lb.applied_revision):
                # an error can be about what ran before: a node that lost its files. It is not applied any more, or the next round calls it active
                lb.applied_revision = min(lb.applied_revision, lb.revision - 1) if what.error else min(what.revision, lb.revision)
                _settle(lb, f"{host}: {what.error}" if what.error else None)
            db.commit()
        done = [i for i in db.scalars(select(LoadBalancer.id).where(LoadBalancer.provisioning_status == "PENDING_DELETE", LoadBalancer.host == host)) if i not in running]
    for lb_id in done:
        one(lb_id, gone=True)


def alive_hosts(db: Session) -> set[str]:
    return set(db.scalars(select(LBAgentHost.host).where(LBAgentHost.last_seen >= now() - timedelta(seconds=HOST_TIMEOUT))))


# ── Delete ────────────────────────────────────────────────────────────────────

def _remove(db: Session, lb: LoadBalancer, gone: bool) -> bool:
    """Whether nothing is left. Raises when something does not let go: the row stays, with the reason."""
    if lb.lb_type == "NLB":
        ovn_l4.delete(lb.id)
        _drop_sources(db, lb.id, set())
    elif lb.host and not gone and lb.host in alive_hosts(db) and now() < (lb.delete_requested_at or now()) + timedelta(seconds=GIVE_UP):
        return False   # its node still has to stop it
    peers.release(lb)
    for owner in ("load_balancer", "load_balancer_internal"):
        dns_names.unregister(f"{owner}:{lb.id}")
    for cert in db.scalars(select(LBCertificate).where(LBCertificate.load_balancer_id == lb.id).with_for_update()):
        keys.let_go(cert.id, cert.container_id, cert.stored)
    event = lb.deleted_by and {"id": lb.id, "name": lb.name, **lb.deleted_by}
    listeners, pools = select(Listener.id).where(Listener.load_balancer_id == lb.id), select(Pool.id).where(Pool.load_balancer_id == lb.id)
    policies = select(L7Policy.id).where(L7Policy.listener_id.in_(listeners))
    for what in (delete(Member).where(Member.pool_id.in_(pools)), delete(HealthMonitor).where(HealthMonitor.pool_id.in_(pools)),
                 delete(L7Rule).where(L7Rule.policy_id.in_(policies)), delete(L7Policy).where(L7Policy.listener_id.in_(listeners)),
                 delete(Pool).where(Pool.load_balancer_id == lb.id), delete(Listener).where(Listener.load_balancer_id == lb.id),
                 delete(LBCertificate).where(LBCertificate.load_balancer_id == lb.id), delete(LoadBalancer).where(LoadBalancer.id == lb.id)):
        db.execute(what.execution_options(synchronize_session=False))
    db.commit()
    if event:   # none for one that was never finished
        peers.publish_event("load_balancer.delete", event)
    return True
