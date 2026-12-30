"""Pools, their members and their health monitor."""
from collections import Counter

from fastapi import APIRouter, HTTPException
from sqlalchemy import delete, func, or_, select, update

from .. import checks, peers, quota, state
from ..access import Caller, Service, changes, lb_of, listener_of, pool_of, save, valid, visible
from ..db import DB
from ..models import HealthMonitor, L7Policy, Listener, LoadBalancer, Member, Pool
from ..schemas import HealthMonitorIn, HealthMonitorUpdate, MemberIn, MemberUpdate, PoolIn, PoolUpdate

router = APIRouter()


def _view(db, pool: Pool) -> dict:
    hm = state.monitor_of(db, pool.id)
    return {**state.pool_view(pool), "members": [state.member_view(m) for m in state.members_of(db, pool.id)], "health_monitor": state.monitor_view(hm) if hm else None}


def _add(db, lb: LoadBalancer, pool: Pool, have: list[Member], values: dict) -> Member:
    checks.member(lb, values)
    if any((m.address, m.protocol_port) == (values["address"], values["protocol_port"]) for m in have):
        raise HTTPException(409, f"{values['address']}:{values['protocol_port']} is a member of the pool already")
    quota.check_room(len(have), 1, quota.MEMBERS, "members in a pool")
    m = Member(pool_id=pool.id, operating_status="OFFLINE" if state.monitor_of(db, pool.id) else "ONLINE", **values)   # until a check has passed
    db.add(m)
    have.append(m)
    return m


def _usual_port(pool: Pool, have: list[Member]) -> int:
    """The port of a member that does not say. Pools made before 2.0 did not keep theirs."""
    return pool.protocol_port or (Counter(m.protocol_port for m in have).most_common(1)[0][0] if have else 80)


@router.post("/listeners/{ref}/pools", status_code=201)
def create_pool(ref: str, payload: PoolIn, current: Service("pool:create"), db: DB):
    """The first pool of a listener gets its traffic, later ones are targets for L7 policies."""
    ls, lb = listener_of(db, current, ref)
    servers = peers.server_group_members(payload.server_group_id, lb.project_id) if payload.server_group_id and not payload.members else []
    ls, lb = listener_of(db, current, ref, change=True)
    values = payload.model_dump(exclude={"members"})
    checks.pool(lb, ls.protocol, values)
    quota.check_room(db.scalar(select(func.count()).select_from(Pool).where(Pool.load_balancer_id == lb.id)), 1, quota.POOLS, "pools in a load balancer")
    pool = Pool(load_balancer_id=lb.id, listener_id=ls.id, protocol=ls.protocol, **values)
    db.add(pool)
    db.flush()
    ls.default_pool_id = ls.default_pool_id or pool.id
    have: list[Member] = []
    for item in [m.model_dump() for m in payload.members or []] or [{**s, "protocol_port": None} for s in servers]:
        _add(db, lb, pool, have, {**item, "protocol_port": item["protocol_port"] or payload.protocol_port})
    save(db, lb, current)
    return _view(db, pool)


@router.get("/pools")
def find_pools(current: Service("pool:list"), db: DB, name: str | None = None, load_balancer: str | None = None, listener: str | None = None):
    rows = select(Pool).join(LoadBalancer, LoadBalancer.id == Pool.load_balancer_id).where(visible(current)).order_by(Pool.created_at, Pool.id)
    if load_balancer:
        rows = rows.where(Pool.load_balancer_id == lb_of(db, current, load_balancer).id)
    if listener:
        rows = rows.where(Pool.listener_id == listener)
    return {"pools": [state.pool_view(r) for r in db.scalars(rows.where(Pool.name == name) if name else rows)]}


@router.get("/pools/{ref}")
def show_pool(ref: str, current: Service("pool:show"), db: DB):
    return _view(db, pool_of(db, current, ref)[0])


@router.put("/pools/{ref}")
def update_pool(ref: str, payload: PoolUpdate, current: Service("pool:update"), db: DB):
    """A new protocol_port is for members that come later."""
    given = changes(payload, "name", "lb_algorithm", "protocol_port", "member_tls")
    pool, lb = pool_of(db, current, ref, change=True)
    if given.get("member_tls") is False:
        given = {"member_ca_pem": None, "member_tls_name": None, **given}
    checks.pool(lb, pool.protocol, {"member_tls": pool.member_tls, **given})
    for field, value in given.items():
        setattr(pool, field, value)
    save(db, lb, current)
    return _view(db, pool)


@router.delete("/pools/{ref}", status_code=204)
def delete_pool(ref: str, current: Service("pool:delete"), db: DB):
    pool, lb = pool_of(db, current, ref, change=True)
    if db.scalar(select(L7Policy.id).where(L7Policy.redirect_pool_id == pool.id).limit(1)):
        raise HTTPException(409, "pool is the target of an L7 policy")
    for what in (update(Listener).where(Listener.default_pool_id == pool.id).values(default_pool_id=None), delete(Member).where(Member.pool_id == pool.id),
                 delete(HealthMonitor).where(HealthMonitor.pool_id == pool.id)):
        db.execute(what.execution_options(synchronize_session=False))
    db.delete(pool)
    save(db, lb, current)


# ── Members ───────────────────────────────────────────────────────────────────

@router.post("/pools/{ref}/members", status_code=201)
def add_pool_member(ref: str, payload: MemberIn, current: Service("member:create"), db: DB):
    pool, lb = pool_of(db, current, ref, change=True)
    have, values = state.members_of(db, pool.id), payload.model_dump()
    values["protocol_port"] = values["protocol_port"] or _usual_port(pool, have)
    if payload.instance_id and (same := next((m for m in have if (m.instance_id, m.address, m.protocol_port) ==
                                              (payload.instance_id, payload.address, values["protocol_port"])), None)):
        return state.member_view(same)   # autoscaling asks again when it did not hear the answer
    m = _add(db, lb, pool, have, values)
    save(db, lb, current)
    return state.member_view(m)


@router.get("/pools/{ref}/members")
def list_pool_members(ref: str, current: Service("member:list"), db: DB):
    return {"members": [state.member_view(m) for m in state.members_of(db, pool_of(db, current, ref)[0].id)]}


def _member(db, pool: Pool, ref: str) -> Member:
    """By its id, or by that of its server."""
    m = db.scalar(select(Member).where(Member.pool_id == pool.id, or_(Member.id == ref, Member.instance_id == ref)).order_by(Member.id != ref, Member.created_at).limit(1))
    if not m:
        raise HTTPException(404, "member not found")
    return m


@router.get("/pools/{ref}/members/{member}")
def show_pool_member(ref: str, member: str, current: Caller("member:show"), db: DB):
    return state.member_view(_member(db, pool_of(db, current, ref)[0], member))


@router.put("/pools/{ref}/members/{member}")
def update_pool_member(ref: str, member: str, payload: MemberUpdate, current: Service("member:update"), db: DB):
    given = changes(payload, "weight", "backup")
    pool, lb = pool_of(db, current, ref, change=True)
    m = _member(db, pool, member)
    checks.member(lb, given)
    for field, value in given.items():
        setattr(m, field, value)
    save(db, lb, current)
    return state.member_view(m)


@router.delete("/pools/{ref}/members/{member}", status_code=204)
def remove_pool_member(ref: str, member: str, current: Service("member:delete"), db: DB):
    """Remove by member id, or every member of a server by the server's id (what the autoscaler knows)."""
    pool, lb = pool_of(db, current, ref, change=True)
    gone = delete(Member).where(Member.pool_id == pool.id, or_(Member.id == member, Member.instance_id == member))
    if not db.execute(gone.execution_options(synchronize_session=False)).rowcount:
        raise HTTPException(404, "member not found")
    save(db, lb, current)


@router.post("/pools/{ref}/sync")
def sync_pool_members(ref: str, current: Caller("pool:sync"), db: DB):
    """The members of a pool with a server group: those of its servers. Ports and weights are the user's and stay."""
    pool, lb = pool_of(db, current, ref)
    if pool.server_group_id:
        servers = peers.server_group_members(pool.server_group_id, lb.project_id)
        pool, lb = pool_of(db, current, ref, change=True)
        have = state.members_of(db, pool.id)
        port, stay = _usual_port(pool, have), []
        new = []
        for s in servers:
            mine = [m for m in have if m.instance_id == s["instance_id"] or (not m.instance_id and m.address == s["address"])]
            for m in mine:
                m.instance_id, m.address = s["instance_id"], s["address"]
            stay += mine
            new += [] if mine else [s]
        for m in have:
            if m not in stay:
                db.delete(m)
        for s in new:
            _add(db, lb, pool, stay, {**s, "protocol_port": port})
        save(db, lb, current)
    return {"members": [state.member_view(m) for m in state.members_of(db, pool.id)]}


# ── Health monitor ────────────────────────────────────────────────────────────

@router.post("/pools/{ref}/health-monitors", status_code=201)
def create_health_monitor(ref: str, payload: HealthMonitorIn, current: Service("health-monitor:create"), db: DB):
    pool, lb = pool_of(db, current, ref, change=True)
    if state.monitor_of(db, pool.id):
        raise HTTPException(409, "the pool has a health monitor already; change that one")
    checks.monitor(lb, pool, payload.type)
    hm = HealthMonitor(pool_id=pool.id, **payload.model_dump())
    db.add(hm)
    save(db, lb, current)
    return state.monitor_view(hm)


def _monitor(db, pool: Pool) -> HealthMonitor:
    if not (hm := state.monitor_of(db, pool.id)):
        raise HTTPException(404, "pool has no health monitor")
    return hm


@router.get("/pools/{ref}/health-monitors")
def show_health_monitor(ref: str, current: Caller("health-monitor:show"), db: DB):
    return state.monitor_view(_monitor(db, pool_of(db, current, ref)[0]))


@router.put("/pools/{ref}/health-monitors")
def update_health_monitor(ref: str, payload: HealthMonitorUpdate, current: Caller("health-monitor:update"), db: DB):
    given = changes(payload, *(f for f in state.MONITOR_FIELDS if f != "expected_codes"))
    pool, lb = pool_of(db, current, ref, change=True)
    hm = _monitor(db, pool)
    old = {f: getattr(hm, f) for f in state.MONITOR_FIELDS}
    if given.get("type", hm.type) not in checks.HTTP:   # what only HTTP knows goes with it
        old.update(url_path="/", http_method="GET", expected_codes=None)
    new = valid(HealthMonitorIn, {**old, **given})
    checks.monitor(lb, pool, new.type)
    for field in state.MONITOR_FIELDS:
        setattr(hm, field, getattr(new, field))
    save(db, lb, current)
    return state.monitor_view(hm)


@router.delete("/pools/{ref}/health-monitors", status_code=204)
def delete_health_monitor(ref: str, current: Caller("health-monitor:delete"), db: DB):
    pool, lb = pool_of(db, current, ref, change=True)
    _monitor(db, pool)
    db.execute(delete(HealthMonitor).where(HealthMonitor.pool_id == pool.id).execution_options(synchronize_session=False))
    db.execute(update(Member).where(Member.pool_id == pool.id).values(operating_status="ONLINE").execution_options(synchronize_session=False))   # nobody looks any more
    save(db, lb, current)
