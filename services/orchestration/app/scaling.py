"""The servers of a scaling group: one more, one less, and the upkeep that orchestration-worker asks for every 30 seconds.

A change is written into the group, under the lock of its row, before compute is asked. So of several callers one makes it, and what a
restart interrupts is finished by the next upkeep. The states of a member are
  creating   compute was asked for it; it has no server id yet
  joining    it is there, and not in the pool of the group yet
  active     it does its work
  error      compute says ERROR
  deleting   it leaves the pool, then it is deleted
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from datetime import datetime, timezone

import requests
from sqlalchemy import delete, select
from shared import catalog
from shared.internal import on_behalf_headers
from shared.refs import path_ref
from shared.servers import all_servers

from . import main as own   # main imports this module last, so its names are looked up when they are needed

log = logging.getLogger("orchestration-api")

MAKING = 600       # seconds until a server that compute has not shown is not waited for any more


class Refused(Exception):
    """The group does not change now; `limit`: because of its own minimum or maximum."""

    def __init__(self, why: str, limit: bool = False):
        super().__init__(why)
        self.limit = limit


class Failed(Exception):
    """Another service did not do it."""

    def __init__(self, why: str, answered: bool = True):
        super().__init__(why)
        self.answered = answered


Unreachable = (catalog.CatalogError, requests.RequestException)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def since(t: datetime | None) -> float:
    return (_now() - (t if t.tzinfo else t.replace(tzinfo=timezone.utc))).total_seconds() if t else float("inf")


# ---- the other services ----

def as_group(group_id: str, project_id: str) -> dict:
    """The headers of the group itself, which is a member of its project."""
    if not project_id:
        raise Failed(f"the scaling group {group_id} has no project")
    return on_behalf_headers({"sub": f"autoscale:{group_id}", "username": "autoscale", "role": "member", "roles": ["member"],
                              "project_id": project_id, "scope_type": "project"})


def _is_ours(r) -> bool:
    """The error comes from the service itself, which says what is wrong in JSON. A proxy before it does not, and the service may still be at work."""
    try:
        return isinstance(r.json(), dict)
    except ValueError:
        return False


def _ask(headers: dict, method: str, service: str, path: str, body: dict | None = None, timeout: int = 30) -> dict | None:
    """The answer; None for a 404 to anything but a POST."""
    try:
        r = catalog.request(method, service, path, headers=headers, json=body, timeout=timeout)
    except catalog.CatalogError as exc:
        raise Failed(str(exc)) from exc
    except requests.RequestException as exc:
        raise Failed(f"{service} did not answer: {type(exc).__name__}", answered=False) from exc
    if r.status_code == 404 and method != "POST":
        return None
    if r.status_code >= 400:
        raise Failed(f"{method} {path} -> {r.status_code} {r.text[:150]}", answered=r.status_code < 500 or _is_ours(r))
    return r.json() if r.content and r.status_code != 204 else {}


_listed: tuple[float, dict] = (0.0, {})
_listing_lock = threading.Lock()


def _listing() -> dict[str, dict]:
    """All servers of the cloud by id, up to 10 seconds old: one list serves the upkeep of all groups."""
    global _listed
    with _listing_lock:
        if time.monotonic() - _listed[0] > 10 or not _listed[0]:
            _listed = (time.monotonic(), {s["id"]: s for s in all_servers(catalog.url("compute"))})
        return _listed[1]


# ---- the group in the database ----

def _locked(db, group_id: str) -> own.ScalingGroup | None:
    return db.scalar(select(own.ScalingGroup).where(own.ScalingGroup.id == group_id).with_for_update().execution_options(populate_existing=True))


def _changeable(db, group_id: str) -> own.ScalingGroup:
    g = _locked(db, group_id)
    if not g:
        raise Refused("The scaling group is gone")
    return g


def _record(db, group_id: str, action: str, reason: str, server_id: str | None, before: int, after: int, cpu: float | None = None) -> None:
    db.add(own.ScalingHistory(group_id=group_id, action=action, reason=reason[:255], server_id=server_id, avg_cpu_before=cpu,
                          instance_count_before=before, instance_count_after=after))


def _there(g: own.ScalingGroup) -> int:
    """The servers of the group, without those that compute is still asked for."""
    return sum(bool(m.server_id) for m in g.instances)


def _worker_may(g: own.ScalingGroup, action: str, count: int) -> None:
    """What a worker saw can be old: another one may have done it since."""
    if len(g.instances) != count:
        raise Refused("The group changed meanwhile")
    last, pause = (g.last_scale_out_at, g.cooldown_seconds) if action == "scale_out" else (g.last_scale_in_at, g.scale_in_cooldown_seconds)
    if since(last) < pause:
        raise Refused(f"The last {action.replace('_', '-')} was less than {pause} s ago")


def _begin(g: own.ScalingGroup, stamp: str) -> dict:
    """The change starts, and its cooldown with it. What was there before, for when it fails."""
    before = {stamp: getattr(g, stamp)}
    setattr(g, stamp, _now())
    return before


# ---- one server more ----

def add(group_id: str, headers: dict, reason: str, cpu: float | None = None, worker: int | None = None) -> str:
    """Make one server, and return the id of the member. `worker`: the servers that it saw."""
    member_id = str(uuid.uuid4())
    with own.SessionLocal() as db:
        g = _changeable(db, group_id)
        if worker is not None:
            _worker_may(g, "scale_out", worker)
        count = len(g.instances)
        if count >= g.max_instances:
            raise Refused("Scaling group already at max_instances limit", limit=True)
        before = _begin(g, "last_scale_out_at")
        name = f"{g.name[:100]}-asg-{member_id[:8]}"
        body = {"name": name, "image": g.image_id, "flavor": g.flavor_id, "network": g.network_id}
        db.add(own.ScalingGroupInstance(id=member_id, group_id=group_id, server_id="", server_name=name, status="creating"))
        db.commit()
    try:
        server = _ask(headers, "POST", "compute", "/servers", body, timeout=50)
    except Failed as exc:
        if not exc.answered:   # compute may be making it: the upkeep looks for its name
            raise Failed(f"{exc}. The server is taken in when it appears") from exc
        with own.SessionLocal() as db:
            if g := _locked(db, group_id):
                for f, v in before.items():
                    setattr(g, f, v)
            db.execute(delete(own.ScalingGroupInstance).where(own.ScalingGroupInstance.id == member_id))
            db.commit()
        raise
    _arrived(group_id, member_id, server, headers, reason, cpu)
    return member_id


def _arrived(group_id: str, member_id: str, server: dict, headers: dict, reason: str, cpu: float | None = None) -> None:
    """Compute has the server: it becomes one of the group, and goes into the pool."""
    with own.SessionLocal() as db:
        g = _locked(db, group_id)
        m = db.get(own.ScalingGroupInstance, member_id) if g else None
        if m and m.status == "creating":   # else another upkeep was here first
            count = _there(g)
            m.server_id, m.ip_address, m.port_id = server["id"], server.get("ip_address"), server.get("port_id")
            m.status = "joining" if g.load_balancer_pool_id else "active"
            _record(db, group_id, "scale_out", reason, server["id"], count, count + 1, cpu)
            db.commit()
    if not m:
        _ask(headers, "DELETE", "compute", f"/servers/{path_ref(server['id'])}")
        raise Refused("The scaling group was deleted meanwhile")
    _join(group_id, member_id, headers)


def _join(group_id: str, member_id: str, headers: dict) -> None:
    """Into the pool. The row of the member is held meanwhile: a pool takes the same server twice, so only one may do it at a time."""
    I = own.ScalingGroupInstance
    with own.SessionLocal() as db:
        g = db.get(own.ScalingGroup, group_id)
        m = db.scalar(select(I).where(I.id == member_id, I.status == "joining").with_for_update(skip_locked=True))
        if not g or not m:
            return
        try:
            address = m.ip_address or (_ask(headers, "GET", "compute", f"/servers/{path_ref(m.server_id)}") or {}).get("ip_address")
            if not address:
                raise Failed("it has no address yet")
            members = f"/pools/{path_ref(g.load_balancer_pool_id)}/members"
            _ask(headers, "DELETE", "load-balancer", f"{members}/{path_ref(m.server_id)}")   # an earlier try may have done it
            _ask(headers, "POST", "load-balancer", members, {"address": address, "protocol_port": 80, "weight": 1, "instance_id": m.server_id})
        except Failed as exc:   # the next upkeep tries it again
            log.warning("Scaling group %s: server %s is not in pool %s yet: %s", group_id, m.server_id, g.load_balancer_pool_id, exc)
            return
        m.status, m.ip_address = "active", address
        db.commit()


# ---- one server less ----

def remove(group_id: str, headers: dict, reason: str, cpu: float | None = None, worker: int | None = None) -> tuple[str, int]:
    """Delete one server, a broken one before the newest one: (its id, how many are left)."""
    with own.SessionLocal() as db:
        g = _changeable(db, group_id)
        if worker is not None:
            _worker_may(g, "scale_in", worker)
        there = [m for m in g.instances if m.status != "deleting"]
        ready = [m for m in there if m.server_id]
        if len(there) <= g.min_instances:
            raise Refused("Scaling group already at min_instances limit", limit=True)
        if not ready:
            raise Refused("The servers of the group are still being made")
        m = max(ready, key=lambda m: (m.status == "error", m.created_at))
        before, member_id, server_id, left = _begin(g, "last_scale_in_at"), m.id, m.server_id, len(there) - 1
        m.status = "deleting"
        db.commit()
    try:
        _leave(group_id, member_id, headers, reason, cpu)
    except Failed:
        with own.SessionLocal() as db:
            if g := _locked(db, group_id):
                m = db.get(own.ScalingGroupInstance, member_id)
                if m:
                    m.status = "joining" if g.load_balancer_pool_id else "active"
                    for f, v in before.items():
                        setattr(g, f, v)
                    db.commit()
        raise
    return server_id, left


def _leave(group_id: str, member_id: str, headers: dict, reason: str, cpu: float | None = None, gone: bool = False) -> None:
    """Out of the pool first, then away. Doing it twice does no harm."""
    with own.SessionLocal() as db:
        g, m = db.get(own.ScalingGroup, group_id), db.get(own.ScalingGroupInstance, member_id)
        if not g or not m:
            return
        pool, server_id = g.load_balancer_pool_id, m.server_id
    if pool:
        _ask(headers, "DELETE", "load-balancer", f"/pools/{path_ref(pool)}/members/{path_ref(server_id)}")
    if not gone:
        _ask(headers, "DELETE", "compute", f"/servers/{path_ref(server_id)}")
    with own.SessionLocal() as db:
        g = _locked(db, group_id)
        count = _there(g) if g else 0
        if db.execute(delete(own.ScalingGroupInstance).where(own.ScalingGroupInstance.id == member_id)).rowcount and g:
            _record(db, group_id, "lost" if gone else "scale_in", reason, server_id, count, count - 1, cpu)
        db.commit()


# ---- the upkeep ----

def tend(group_id: str) -> None:
    """What the group needs without being asked: finish what was interrupted, and notice servers that are gone."""
    with own.SessionLocal() as db:
        g = db.get(own.ScalingGroup, group_id)
        if not g:
            return
        headers, project = as_group(g.id, g.project_id), g.project_id
        members = [(m.id, m.server_id, m.server_name, m.status, since(m.created_at)) for m in g.instances]
    try:
        servers = _listing()
    except (*Unreachable, ValueError) as exc:   # without a list nothing is known to be gone
        log.warning("Scaling group %s: the servers of compute are not known: %s", group_id, exc)
        servers = None
    for member in members:
        try:
            _tend_member(group_id, project, headers, servers, *member)
        except (Failed, Refused) as exc:
            log.warning("Scaling group %s: server %s: %s", group_id, member[1] or member[2], exc)


def _tend_member(group_id, project, headers, servers, member_id, server_id, name, status, age) -> None:
    if status == "creating":
        found = next((s for s in (servers or {}).values() if s["name"] == name and s["project_id"] == project), None)
        if found:
            _arrived(group_id, member_id, found, headers, "A creation that was interrupted")
        elif servers is not None and age > MAKING:
            with own.SessionLocal() as db:
                db.execute(delete(own.ScalingGroupInstance).where(own.ScalingGroupInstance.id == member_id, own.ScalingGroupInstance.status == "creating"))
                db.commit()
        return
    if status == "deleting":
        _leave(group_id, member_id, headers, "A removal that was interrupted")
        return
    if servers is not None and server_id not in servers:
        there = _ask(headers, "GET", "compute", f"/servers/{path_ref(server_id)}")   # the list can be older than the server
        if there is None or there.get("status") == "DELETED":
            _leave(group_id, member_id, headers, "The server no longer exists", gone=True)
            return
    if status == "joining":
        _join(group_id, member_id, headers)
        return
    broken = (servers or {}).get(server_id, {}).get("status")
    if broken and (broken == "ERROR") != (status == "error"):
        with own.SessionLocal() as db:
            m = db.get(own.ScalingGroupInstance, member_id, with_for_update=True)
            if m and m.status == status:
                m.status = "error" if broken == "ERROR" else "active"
                db.commit()
