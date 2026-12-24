"""The nodes of ALBs: which ones, and what happens when one is silent, is emptied, or has to give the address away.

SINGLE: `host` runs it. ACTIVE_STANDBY: two sides on different nodes run it, each with a port and an address of its own, and the
keepalived of the two decide who has the VIP. `host` is then the one that says it has it. Nothing here takes part in that decision,
so it works while the controllers are away.
"""
import logging
from collections import Counter
from datetime import timedelta

from fastapi import HTTPException
from shared import segments
from shared.events import about
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from . import apply, peers
from .db import SessionLocal
from .models import PAIR, SINGLE, LBAgentHost, LBSide, LoadBalancer, now

log = logging.getLogger("load-balancer-api")
SWITCH = 60   # seconds that a node has to give the address away


def pick(db: Session, exclude=(), reach: list[str] | None = None, standby: bool = False) -> str | None:
    """The node that will run an ALB, or a side of one: of the enabled nodes with a live lb-worker the one with the fewest; on a routed
    network one of `reach`, the nodes that reach the segment of the VIP. `standby`: one that can be half of a pair."""
    alive = apply.alive_hosts(db)
    able = set(db.scalars(select(LBAgentHost.host).where(LBAgentHost.standby))) if standby else None
    nodes = [h for h in peers.compute_hosts() or sorted(alive) if h not in exclude and (not alive or h in alive) and (able is None or h in able)]
    used = Counter(dict(db.execute(select(LoadBalancer.host, func.count()).where(LoadBalancer.lb_type == "ALB", LoadBalancer.topology == SINGLE).group_by(LoadBalancer.host)).all()))
    used.update(dict(db.execute(select(LBSide.host, func.count()).group_by(LBSide.host)).all()))
    return min(segments.reaching(nodes, reach), key=lambda h: (used[h], h), default=None)


def on(host: str):
    """The condition for the load balancers that `host` has something of."""
    return or_(LoadBalancer.host == host, LoadBalancer.id.in_(select(LBSide.load_balancer_id).where(LBSide.host == host)))


def reach_of(lb: LoadBalancer) -> list[str] | None:
    """On a routed network the VIP keeps its address, so only a node of its segment can take it."""
    return segments.ask(peers.net, [("port", lb.vip_port_id)])


# ── Two sides ─────────────────────────────────────────────────────────────────

def pair(db: Session, lb: LoadBalancer) -> bool:
    """Give a load balancer that runs on `host` a second side. Whether that is possible; the caller commits."""
    if ":" in lb.vip_address:
        raise HTTPException(409, "ACTIVE_STANDBY needs an IPv4 address: OVN moves no other")
    have = {s.host for s in lb.sides}   # some may be left when it was SINGLE for a moment only
    if len(have) != 2 or lb.host not in have:
        first = db.get(LBAgentHost, lb.host)
        second = next(iter(have - {lb.host}), None) or (first and first.standby and pick(db, {lb.host}, reach_of(lb), standby=True))
        if not second:
            return False
        db.add_all(LBSide(load_balancer_id=lb.id, host=h, created_at=now() + timedelta(microseconds=i)) for i, h in enumerate((lb.host, second)) if h not in have)
        db.flush()
        db.expire(lb, ["sides"])
    lb.topology = PAIR
    return True


def ready(db: Session, side: LBSide) -> bool:
    return side.applied_revision > 0 and not side.error and side.host in apply.alive_hosts(db)


def other(lb: LoadBalancer) -> LBSide | None:
    return next((s for s in lb.sides if s.host != lb.host), None)


def _replace(db: Session, lb_id: str, old: str, new: str) -> None:
    """A side moves to another node. Its port goes first: what may still run on the old node is cut off by that."""
    lb = db.get(LoadBalancer, lb_id, with_for_update=True, populate_existing=True)
    side = lb and lb.topology == PAIR and lb.provisioning_status != "PENDING_DELETE" and next((s for s in lb.sides if s.host == old), None)
    if not side or any(s.host == new for s in lb.sides):
        db.rollback()
        return
    if side.port_id:
        peers.remove(f"/ports/{side.port_id}")
    if lb.host == old:
        lb.host = next((s.host for s in lb.sides if s.host != old), new)
    if lb.wanted_host == old:
        lb.wanted_host = lb.wanted_at = None
    db.delete(side)
    db.add(LBSide(load_balancer_id=lb.id, host=new))
    apply.changed(lb)
    db.commit()
    log.info("ALB %s: its side on %s is on %s now", lb_id, old, new)


def _move(db: Session, lb_id: str, old: str, new: str) -> bool:
    """A SINGLE one runs on another node."""
    lb = db.get(LoadBalancer, lb_id, with_for_update=True, populate_existing=True)
    if not lb or lb.host != old or lb.topology != SINGLE or lb.provisioning_status == "PENDING_DELETE":
        db.rollback()
        return False
    lb.host = new
    apply.changed(lb)
    event = moved(lb, old)
    db.commit()
    log.info("ALB %s moves from %s to %s", lb_id, old, new)
    peers.publish_event("load_balancer.failover", event)
    return True


def moved(lb: LoadBalancer, old: str) -> dict:
    return {"id": lb.id, "name": lb.name, "old_host": old, "new_host": lb.host, "timestamp": now().isoformat(), **about(lb.project_id, None)}


def switch(lb: LoadBalancer) -> None:
    """The other side takes the address: lb-worker on this one lets go of it."""
    lb.wanted_host, lb.wanted_at = other(lb).host, now()


def give_away(lb: LoadBalancer, host: str) -> str | None:
    """What lb-worker on `host` hears when it has to let go of the address: which request this is. It does each of them once."""
    if lb.wanted_host and lb.wanted_host != host and lb.wanted_at > now() - timedelta(seconds=SWITCH):
        return lb.wanted_at.isoformat()
    return None


def failover(db: Session, lb: LoadBalancer) -> None:
    """On request. `lb` is locked."""
    if lb.lb_type == "NLB":
        raise HTTPException(400, "an NLB runs on every node, so there is nothing to move")
    if lb.topology == PAIR:
        side = other(lb)
        if not side or not ready(db, side):
            raise HTTPException(409, "the standby cannot take over now" + (f": {side.host}: {side.error}" if side and side.error else ""))
        switch(lb)
        db.commit()
        return
    lb_id, old, new = lb.id, lb.host, pick(db, {lb.host}, reach_of(lb))
    if not new:
        raise HTTPException(409, "no other enabled compute node with a live lb-worker can take it")
    db.commit()
    if _move(db, lb_id, old, new):
        apply.one(lb_id)


# ── Regular work ──────────────────────────────────────────────────────────────

def _albs(db: Session, *where) -> list[str]:
    return list(db.scalars(select(LoadBalancer.id).where(LoadBalancer.lb_type == "ALB", LoadBalancer.vip_port_id.is_not(None),
                                                         LoadBalancer.provisioning_status != "PENDING_DELETE", *where)))


def _reach(lb: LoadBalancer) -> tuple[bool, list[str] | None]:
    try:
        return True, reach_of(lb)
    except Exception as exc:
        log.warning("ALB %s: cannot ask networking which nodes reach its VIP, it stays where it is: %s", lb.id, exc)
        return False, None


def fail_over() -> None:
    """What ran on a node whose lb-worker is silent runs on another one."""
    with SessionLocal() as db:
        alive = apply.alive_hosts(db)
        if not alive:   # nobody was heard of, because this service was away or all nodes are down: nowhere to go
            return
        for lb_id in _albs(db):
            lb = db.get(LoadBalancer, lb_id, populate_existing=True)
            if not lb:
                continue
            dead = [h for h in apply.hosts_of(lb) if h not in alive]
            if dead:
                known, reach = _reach(lb)
                for old in dead if known else []:
                    if new := pick(db, {old, *apply.hosts_of(lb)}, reach, standby=lb.topology == PAIR):
                        _replace(db, lb_id, old, new) if lb.topology == PAIR else _move(db, lb_id, old, new)
                if not known:
                    continue
            lb = db.get(LoadBalancer, lb_id, with_for_update=True, populate_existing=True)
            if lb and lb.provisioning_status != "PENDING_DELETE":
                missing = [h for h in apply.hosts_of(lb) if h not in alive]
                if lb.topology == PAIR:
                    apply.settle_sides(db, lb)
                elif lb.operating_status == "ERROR" and not missing:
                    lb.operating_status = "ONLINE"
                elif missing and lb.operating_status != "ERROR":
                    lb.operating_status = "ERROR"
                    log.warning("ALB %s: %s is silent, and no other node can take it", lb_id, lb.host)
            db.commit()


def leave_drained() -> None:
    """ALBs leave a node that is being emptied (`cloudx host drain`), as its servers do."""
    drained = peers.draining()
    if not drained:
        return
    with SessionLocal() as db:
        alive = apply.alive_hosts(db)
        for lb_id in _albs(db, or_(*(on(h) for h in sorted(drained)))):
            lb = db.get(LoadBalancer, lb_id, populate_existing=True)
            for old in [h for h in apply.hosts_of(lb) if h in drained and h in alive] if lb else []:   # fail_over does the others
                if lb.topology == PAIR and lb.host == old and (side := other(lb)) and side.host not in drained and ready(db, side):
                    lb = db.get(LoadBalancer, lb_id, with_for_update=True, populate_existing=True)
                    if lb.host == old and not give_away(lb, old):
                        switch(lb)
                    db.commit()
                    break   # its side here goes once the address is on the other
                known, reach = _reach(lb)
                if known and (new := pick(db, {old, *apply.hosts_of(lb)}, reach, standby=lb.topology == PAIR)):
                    _replace(db, lb_id, old, new) if lb.topology == PAIR else _move(db, lb_id, old, new)
                    break
