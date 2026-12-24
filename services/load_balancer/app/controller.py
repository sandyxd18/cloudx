"""The regular work, done by one process of all controllers: what failed is tried again, load balancers of a node that died move, OVN is
compared with the database, and the health of the members of NLBs is read."""
import logging
import math
import os
import threading
import time
from collections import Counter
from datetime import timedelta

from shared import segments
from shared.events import about
from shared.samples import Samples
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import apply, keys, peers, state
from .db import SessionLocal, controller
from .drivers import ovn_l4
from .models import HealthMonitor, LBCertificate, Listener, LoadBalancer, Member, Pool, now

log = logging.getLogger("load-balancer-api")
INTERVAL, COMPARE, UNFINISHED = 10, 30, 300   # seconds: between two rounds, between two comparisons with OVN, until a request that makes one is dead
KEY_MOVE_DELAY = int(os.getenv("LB_KEY_MOVE_DELAY", "3600"))   # seconds: by then no other controller runs a version that looks for keys in the database
WARN_DAYS = (30, 7, 1)
_started = time.monotonic()
_samples = Samples()
_measured = 0
_failing: dict[str, str] = {}   # step -> why it failed last time


# ── Nodes of ALBs ─────────────────────────────────────────────────────────────

def pick_host(db: Session, exclude: str | None = None, reach: list[str] | None = None) -> str | None:
    """The node that will run an ALB: of the enabled nodes with a live lb-worker the one with the fewest ALBs; on a routed network one
    of `reach`, the nodes that reach the segment of the VIP."""
    alive = apply.alive_hosts(db)
    nodes = [h for h in peers.compute_hosts() or sorted(alive) if h != exclude and (not alive or h in alive)]
    used = Counter(dict(db.execute(select(LoadBalancer.host, func.count()).where(LoadBalancer.lb_type == "ALB").group_by(LoadBalancer.host)).all()))
    return min(segments.reaching(nodes, reach), key=lambda h: (used[h], h), default=None)


def fail_over() -> None:
    """ALBs of a node whose lb-worker is silent move to another one."""
    with SessionLocal() as db:
        alive = apply.alive_hosts(db)
        if not alive:   # nobody was heard of, because this service was away or all nodes are down: nowhere to go
            return
        for lb_id in db.scalars(select(LoadBalancer.id).where(LoadBalancer.lb_type == "ALB", LoadBalancer.vip_port_id.is_not(None),
                                                              LoadBalancer.provisioning_status != "PENDING_DELETE")).all():
            lb = db.get(LoadBalancer, lb_id)
            old = lb.host
            if old in alive:
                if lb.operating_status == "ERROR":
                    lb.operating_status = "ONLINE"
                    db.commit()
                continue
            try:   # on a routed network the VIP keeps its address, so only a node of its segment can take it
                reach = segments.ask(peers.net, [("port", lb.vip_port_id)])
            except Exception as exc:
                log.warning("ALB %s: cannot ask networking which nodes reach its VIP, failover waits: %s", lb_id, exc)
                continue
            new = pick_host(db, exclude=old, reach=reach)
            lb = db.get(LoadBalancer, lb_id, with_for_update=True, populate_existing=True)
            if lb and lb.host == old and lb.provisioning_status != "PENDING_DELETE":
                if new:
                    lb.host = new
                    apply.changed(lb)
                    log.info("ALB %s moves from %s to %s", lb_id, old, new)
                elif lb.operating_status != "ERROR":
                    lb.operating_status = "ERROR"
                    log.warning("ALB %s: %s is silent, and no other node can take it", lb_id, old)
            db.commit()
            if lb and new and lb.host == new:
                peers.publish_event("load_balancer.failover", {"id": lb_id, "name": lb.name, "old_host": old, "new_host": new, "timestamp": now().isoformat(),
                                                         **about(lb.project_id, None)})


# ── What is not there yet ─────────────────────────────────────────────────────

def unfinished() -> None:
    with SessionLocal() as db:
        for lb in db.scalars(select(LoadBalancer).where(LoadBalancer.provisioning_status == "PENDING_CREATE", LoadBalancer.vip_port_id.is_(None),
                                                        LoadBalancer.created_at < now() - timedelta(seconds=UNFINISHED))):
            lb.provisioning_status, lb.status_reason = "ERROR", "it was not finished, because the service stopped; delete it and create it again"
        db.commit()
        waiting = db.execute(select(LoadBalancer.id, LoadBalancer.lb_type).where(LoadBalancer.provisioning_status != "ACTIVE")
                             .order_by(LoadBalancer.created_at)).all()
    if any(kind == "NLB" for _, kind in waiting):
        ovn_l4.Ovn()   # raises when OVN does not answer: every one of them would wait for the same
    for lb_id, _ in waiting:
        apply.one(lb_id)


def compare() -> None:
    """OVN has what the database says, and nothing else."""
    ovn = ovn_l4.Ovn()
    with SessionLocal() as db:
        nlbs = db.scalars(select(LoadBalancer.id).where(LoadBalancer.lb_type == "NLB", LoadBalancer.provisioning_status == "ACTIVE")).all()
        listeners = set(db.scalars(select(Listener.id)))
    ovn_l4.remove_strays(ovn, listeners)
    ports = peers.ports_by_ip() if nlbs else {}
    for lb_id in nlbs:
        apply.one(lb_id, ovn, ports)


# ── Health of the members of NLBs ─────────────────────────────────────────────

def read_health() -> None:
    """ovn-controller probes them and publishes the result in the southbound database. Those of ALBs come from lb-worker."""
    status = ovn_l4.health()   # {(listener id, ip, port): "online" | "offline" | "error"}
    if not status:
        return
    with SessionLocal() as db:
        rows = db.execute(select(Member, Listener.id).join(Pool, Member.pool_id == Pool.id).join(HealthMonitor, HealthMonitor.pool_id == Pool.id)
                          .join(Listener, Listener.default_pool_id == Pool.id).join(LoadBalancer, LoadBalancer.id == Pool.load_balancer_id)
                          .where(LoadBalancer.lb_type == "NLB")).all()
        for m, listener_id in rows:
            found = status.get((listener_id, m.address, m.protocol_port))
            if found and m.operating_status != (new := "ONLINE" if found == "online" else "OFFLINE"):
                m.operating_status = new
        db.commit()


def measure() -> None:
    """The health of the members of each NLB, every 30 s. OVN counts no traffic."""
    global _measured
    at = int(time.time()) // 30 * 30
    if at == _measured:
        return
    _measured = at
    with SessionLocal() as db:
        states: dict[str, list[str]] = {}
        for lb_id, status in db.execute(select(Pool.load_balancer_id, Member.operating_status).join(Member, Member.pool_id == Pool.id)):
            states.setdefault(lb_id, []).append(status)
        for lb in db.scalars(select(LoadBalancer).where(LoadBalancer.lb_type == "NLB")):
            mine = states.get(lb.id, [])
            _samples.add("load_balancer", lb.id, lb.project_id, {"lb_members_total": len(mine), "lb_members_healthy": mine.count("ONLINE")}, at=at)
    _samples.flush()


# ── Certificates ──────────────────────────────────────────────────────────────

def move_keys() -> None:
    """Private keys that an older version left in the database go to key-manager."""
    if time.monotonic() - _started < KEY_MOVE_DELAY:
        return
    with SessionLocal() as db:
        for cert_id in db.scalars(select(LBCertificate.id).where(LBCertificate.container_id.is_(None))).all():
            cert = db.get(LBCertificate, cert_id)
            project = cert and db.scalar(select(LoadBalancer.project_id).where(LoadBalancer.id == cert.load_balancer_id))
            if not project or not (columns := keys.move(cert, project)):
                continue
            db.rollback()
            cert = db.get(LBCertificate, cert_id, with_for_update=True, populate_existing=True)
            if cert and not cert.container_id:
                for field, value in columns.items():
                    setattr(cert, field, value)
                db.commit()
                log.info("the key of certificate %s is in key-manager now", cert_id)
            else:   # renewed or deleted meanwhile
                db.rollback()
                keys.let_go(cert_id, columns["container_id"], True)


def expiring() -> None:
    """An event 30, 7 and 1 days before a certificate that a listener serves expires."""
    with SessionLocal() as db:
        used: dict[str, list[str]] = {}
        for ls in db.scalars(select(Listener).where(Listener.certificate_id.is_not(None))):
            for cert_id in state.certificate_ids(ls):
                used.setdefault(cert_id, []).append(ls.id)
        for cert in db.scalars(select(LBCertificate).where(LBCertificate.id.in_(used))).all() if used else []:
            if not (ends := keys.facts(cert)["not_after"]):
                continue
            left = (ends - now()) / timedelta(days=1)
            stage = min((d for d in WARN_DAYS if left <= d), default=None)
            if stage is None or (cert.warned is not None and cert.warned <= stage):
                continue
            lb = db.get(LoadBalancer, cert.load_balancer_id)
            event = {"id": lb.id, "name": lb.name, "certificate_id": cert.id, "certificate_name": cert.name, "not_after": ends.isoformat(), "days": max(math.ceil(left), 0),
                     "listeners": used[cert.id], **about(lb.project_id, None)}
            cert.warned = stage
            db.commit()
            peers.publish_event("load_balancer.certificate_expiring", event)


# ── The loop ──────────────────────────────────────────────────────────────────

def warn_about_listeners() -> None:
    """Listeners of older versions that this one would refuse: an operator has to tell their owners."""
    with SessionLocal() as db:
        for ls, owner in db.execute(select(Listener, LBCertificate.load_balancer_id).join(LoadBalancer, LoadBalancer.id == Listener.load_balancer_id)
                                    .outerjoin(LBCertificate, LBCertificate.id == Listener.certificate_id)
                                    .where(LoadBalancer.lb_type == "ALB", Listener.protocol == "HTTPS")):
            if not ls.certificate_id:
                log.warning("listener %s of load balancer %s is HTTPS without a certificate: it answers plain HTTP", ls.id, ls.load_balancer_id)
            elif owner != ls.load_balancer_id:
                log.warning("listener %s of load balancer %s uses a certificate that is not its own: it is not served", ls.id, ls.load_balancer_id)


def round_(compared: float) -> float:
    """One round; the time of the last comparison with OVN. A step that fails does not stop the others, and is logged when its reason is new."""
    with controller() as mine:
        if not mine:
            return compared
        due = time.monotonic() - compared >= COMPARE
        for step in (fail_over, unfinished, *([compare] if due else []), read_health, measure, move_keys, expiring):
            try:
                step()
                if _failing.pop(step.__name__, None):
                    log.info("%s works again", step.__name__)
            except Exception as exc:
                if _failing.get(step.__name__) != str(exc):
                    log.warning("%s failed, trying again: %s", step.__name__, exc)
                _failing[step.__name__] = str(exc)
        return time.monotonic() if due else compared


def _loop() -> None:
    compared = float("-inf")
    while True:
        time.sleep(INTERVAL)
        try:
            compared = round_(compared)
        except Exception as exc:   # the database is away
            log.warning("round failed, trying again: %s", exc)


def start() -> None:
    warn_about_listeners()
    threading.Thread(target=_loop, daemon=True).start()
