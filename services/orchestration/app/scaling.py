"""The servers of a scaling group: as many as are wanted, spread over nodes and zones, and in the pool of the group.

Whoever wants another number (a user, an alarm, the CPU target) only writes it into the group. One instance of orchestration-api at a
time then holds the group and makes or deletes servers until the number is right. It works at once after a change, and again in the
upkeep that orchestration-worker asks for every 30 seconds. When it dies, its hold ends after HOLD seconds and another one goes on.
A member is written down before compute is asked for it. The states of a member are
  creating   compute was asked for it; it has no server id yet
  joining    it is there, and not in the pool of the group yet
  active     it does its work
  error      compute says ERROR
  draining   it gets no new connections and finishes those that it has
  deleting   it leaves the pool, then it is deleted
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import requests
from sqlalchemy import delete, or_, select, update
from shared import catalog
from shared.events import about
from shared.internal import on_behalf_headers
from shared.refs import path_ref
from shared.servers import all_servers

from . import main as own   # main imports this module last, so its names are looked up when they are needed

log = logging.getLogger("orchestration-api")

HOLD = 90            # seconds that a group stays with one instance; more than the longest call takes
MAKING = 600         # seconds until a server that compute has not shown is not waited for any more
WORKS = 40           # seconds that one upkeep, or the deletion of a group, works in a request; the next upkeep goes on
FOLLOWS = 600        # seconds that a change is followed in the background
PAUSES = (30, 60, 120, 240, 480, 900)   # seconds until a server that could not be made is tried again
VERSIONS = 20        # versions of a template that are kept without a server that uses them
LEAVING = ("draining", "deleting")


class Refused(Exception):
    """The group does not change now; `limit`: because of its own minimum or maximum."""

    def __init__(self, why: str, limit: bool = False):
        super().__init__(why)
        self.limit = limit


class Failed(Exception):
    """Another service did not do it."""

    def __init__(self, why: str, answered: bool = True, status: int = 0):
        super().__init__(why)
        self.answered, self.status = answered, status


class Lost(Exception):
    """Another instance holds the group now."""


class Gone(Lost):
    """The group is not there any more."""


Unreachable = (catalog.CatalogError, requests.RequestException)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def since(t: datetime | None) -> float:
    return (_now() - (t if t.tzinfo else t.replace(tzinfo=timezone.utc))).total_seconds() if t else float("inf")


_rpc = None


def publish_event(event_type: str, payload: dict) -> None:
    """Never raises: a broker that is away does not fail a group."""
    global _rpc
    try:
        if _rpc is None:
            from shared.rpc import RPCClient
            _rpc = RPCClient()
        _rpc.publish_event(event_type, payload)
    except Exception as exc:
        log.warning("event %s not sent: %s", event_type, exc)


def event(g: own.ScalingGroup, user: dict | None = None, **more) -> dict:
    return {"scaling_group_id": g.id, "name": g.name, "desired_instances": g.desired_instances, **about(g.project_id, user), **more}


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


def ask(headers: dict, method: str, service: str, path: str, body: dict | None = None, timeout: int = 30) -> dict | None:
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
        ours = _is_ours(r)
        why = r.json().get("detail") if ours else None
        raise Failed(f"{service}: {why if isinstance(why, str) else f'{method} {path} -> {r.status_code} {r.text[:150]}'}",
                     answered=r.status_code < 500 or ours, status=r.status_code)
    return r.json() if r.content and r.status_code != 204 else {}


_listed: tuple[float, dict] = (0.0, {})
_listing_lock = threading.Lock()


def _listing(age: float = 10) -> dict[str, dict]:
    """All servers of the cloud by id, up to `age` seconds old: one list serves the upkeep of all groups."""
    global _listed
    with _listing_lock:
        if not _listed[0] or time.monotonic() - _listed[0] >= age:
            _listed = (time.monotonic(), {s["id"]: s for s in all_servers(catalog.url("compute"))})
        return _listed[1]


# ---- the group in the database ----

def _locked(db, group_id: str) -> own.ScalingGroup | None:
    g = db.scalar(select(own.ScalingGroup).where(own.ScalingGroup.id == group_id).with_for_update().execution_options(populate_existing=True))
    if g and not g.templates:   # made by an orchestration-api from before 2.0 during an upgrade: as orchestration_0006 does it
        g.templates.append(own.GroupTemplate(version=g.template_version, image_id=g.image_id, flavor_id=g.flavor_id, network_id=g.network_id))
        g.desired_instances = min(max(len(staying(g)), g.min_instances), g.max_instances)
        db.flush()
    return g


def staying(g: own.ScalingGroup) -> list[own.ScalingGroupInstance]:
    """The members that count, those that are being made among them."""
    return [m for m in g.instances if m.status not in LEAVING]


def _there(g: own.ScalingGroup) -> int:
    """The servers of the group, without those that compute is still asked for."""
    return sum(bool(m.server_id) for m in g.instances)


def _record(db, group_id: str, action: str, reason: str, server_id: str | None, before: int, after: int, cpu: float | None = None) -> None:
    db.add(own.ScalingHistory(group_id=group_id, action=action, reason=reason[:255], server_id=server_id, avg_cpu_before=cpu,
                              instance_count_before=before, instance_count_after=after))


def want(g: own.ScalingGroup, number: int, reason: str, cpu: float | None = None) -> bool:
    """Another number for a locked group. It is tried at once, whatever failed before."""
    if number == g.desired_instances:
        return False
    g.desired_instances, g.scale_reason, g.scale_cpu, g.tries, g.retry_at = number, reason[:255], cpu, 0, None
    return True


def _automatic(g: own.ScalingGroup, by: int, seen: int | None) -> int:
    """The number that an alarm or the CPU target asks for. What they saw can be old: another one may have asked already."""
    here, what = len(staying(g)), "scale-out" if by > 0 else "scale-in"
    if not g.is_active:
        raise Refused("The group is not active")
    if seen is not None and len(g.instances) != seen:
        raise Refused("The group changed meanwhile")
    if by > 0 and here < g.desired_instances:
        raise Refused("The group is still growing")
    if by < 0 and here > g.desired_instances:
        raise Refused("The group is still shrinking")
    last, pause = (g.last_scale_out_at, g.cooldown_seconds) if by > 0 else (g.last_scale_in_at, g.scale_in_cooldown_seconds)
    if since(last) < pause:
        raise Refused(f"The last {what} was less than {pause} s ago")
    return (g.desired_instances if by > 0 else here) + by   # a group that cannot grow makes do with what is there


def change(group_id: str, reason: str, by: int = 0, to: int | None = None, cpu: float | None = None, automatic: bool = False,
           seen: int | None = None, user: dict | None = None) -> None:
    """Another number of servers: `to`, or `by` more or less."""
    with own.SessionLocal() as db:
        g = _locked(db, group_id)
        if not g or g.status == "deleting":
            raise Refused("The scaling group is being deleted" if g else "The scaling group is gone")
        before = g.desired_instances
        if to is None:
            to = _automatic(g, by, seen) if automatic else before + by
            if to > g.max_instances:
                raise Refused(f"Scaling group already at max_instances limit ({g.max_instances})", limit=True)
            if to < g.min_instances:
                raise Refused(f"Scaling group already at min_instances limit ({g.min_instances})", limit=True)
        elif not g.min_instances <= to <= g.max_instances:
            raise Refused(f"The number has to be between {g.min_instances} and {g.max_instances}", limit=True)
        if not want(g, to, reason, cpu):
            return
        if to > before:
            g.last_scale_out_at = _now()
        else:
            g.last_scale_in_at = _now()
        told = event(g, user, before=before, reason=reason)
        db.commit()
    publish_event("scaling_group.scale", told)
    follow(group_id)


# ---- who works on a group ----

@dataclass
class Hold:
    """This instance has the group: nobody else makes or deletes its servers meanwhile."""
    group_id: str
    project_id: str
    token: str
    wrong: list[str] = field(default_factory=list)   # what did not work

    @property
    def headers(self) -> dict:
        return as_group(self.group_id, self.project_id)

    def group(self, db) -> own.ScalingGroup:
        """The locked row, and HOLD seconds more to work on it."""
        g = _locked(db, self.group_id)
        if not g:
            raise Gone()
        if g.held_by != self.token:
            raise Lost()
        g.held_until = _now() + timedelta(seconds=HOLD)
        return g

    def ask(self, *args, **kw) -> dict | None:
        headers = self.headers
        with own.SessionLocal() as db:
            self.group(db)
            db.commit()
        return ask(headers, *args, **kw)


def _take(group_id: str) -> Hold | None:
    token, G = str(uuid.uuid4()), own.ScalingGroup
    with own.SessionLocal() as db:
        got = db.execute(update(G).where(G.id == group_id, or_(G.held_until.is_(None), G.held_until < _now()))
                         .values(held_by=token, held_until=_now() + timedelta(seconds=HOLD)).execution_options(synchronize_session=False)).rowcount
        project = db.scalar(select(G.project_id).where(G.id == group_id)) if got else None
        db.commit()
    return Hold(group_id, project or "", token) if got else None


def _let_go(hold: Hold) -> None:
    G = own.ScalingGroup
    with own.SessionLocal() as db:
        db.execute(update(G).where(G.id == hold.group_id, G.held_by == hold.token).values(held_by=None, held_until=None).execution_options(synchronize_session=False))
        db.commit()


def run_async(do, *args) -> None:   # tests replace this to run inline
    threading.Thread(target=do, args=args, daemon=True).start()


def follow(group_id: str) -> None:
    """Begin at once, not with the next upkeep."""
    run_async(_follow, group_id)


def _follow(group_id: str) -> None:
    try:
        tend(group_id, FOLLOWS, age=0)
    except Exception:
        log.exception("Scaling group %s: its change goes on with the next upkeep", group_id)


def tend(group_id: str, seconds: float = WORKS, age: float = 10) -> None:
    """Make the group what it should be, as far as that goes in this time. Whoever holds it already does it alone. `age`: of the list of servers."""
    until = time.monotonic() + seconds
    while hold := _take(group_id):
        try:
            _work(hold, until, age)
        except Lost:
            return
        finally:
            _let_go(hold)
        if hold.wrong or time.monotonic() > until or not _unfinished(group_id):   # it may have changed just before it was let go
            return


def _unfinished(group_id: str) -> bool:
    with own.SessionLocal() as db:
        g = db.get(own.ScalingGroup, group_id)
        if not g:
            return False
        here = len(staying(g))
        return here > 0 if g.status == "deleting" else here > g.desired_instances or (here < g.desired_instances and since(g.retry_at) >= 0)


def _work(hold: Hold, until: float, age: float) -> None:
    with own.SessionLocal() as db:
        g = hold.group(db)
        members = [(m.id, m.server_id, m.server_name, m.status, since(m.created_at), since(m.leaves_at)) for m in g.instances]
        db.commit()
    try:
        servers = _listing(age)
    except (*Unreachable, ValueError) as exc:   # without a list nothing is known to be gone
        log.warning("Scaling group %s: the servers of compute are not known: %s", hold.group_id, exc)
        servers = None
    for member in members:
        _trying(hold, member[1] or member[2], _tend_member, servers, *member)
    failed = False
    while not failed and time.monotonic() < until:
        if _shrink(hold, servers or {}):
            continue
        try:
            if not _grow(hold):
                break
        except Failed as exc:
            hold.wrong.append(str(exc))
            failed = True
    _finish(hold, failed)


def _trying(hold: Hold, what: str, do, *args) -> None:
    try:
        do(hold, *args)
    except Failed as exc:
        log.warning("Scaling group %s: server %s: %s", hold.group_id, what, exc)
        hold.wrong.append(str(exc))


def _finish(hold: Hold, failed: bool) -> None:
    """Say in the group what is wrong, and when a server that could not be made is tried again."""
    told = None
    with own.SessionLocal() as db:
        g = hold.group(db)
        if g.status == "deleting" and not g.instances:
            db.delete(g)
            db.commit()
            return
        complete = len(staying(g)) >= g.desired_instances
        if failed:
            g.retry_at = _now() + timedelta(seconds=PAUSES[min(g.tries, len(PAUSES) - 1)])
            g.tries += 1
        elif complete:
            g.tries, g.retry_at = 0, None
        if complete:
            g.scale_reason = g.scale_cpu = None
        wrong = hold.wrong[0][:255] if hold.wrong else None if complete else g.problem
        if wrong and not g.problem:
            told = event(g, reason=wrong)
        g.problem = wrong
        db.commit()
    if told:
        log.warning("Scaling group %s: %s", hold.group_id, wrong)
        publish_event("scaling_group.error", told)


# ---- one server more ----

def _grow(hold: Hold) -> bool:
    """Make one server, if one is missing."""
    member_id = str(uuid.uuid4())
    with own.SessionLocal() as db:
        g = hold.group(db)
        here = staying(g)
        if g.status == "deleting" or len(here) >= g.desired_instances or since(g.retry_at) < 0:
            return False
        t = db.scalar(select(own.GroupTemplate).where(own.GroupTemplate.group_id == g.id, own.GroupTemplate.version == g.template_version))
        used = Counter(m.zone for m in here)
        zones = sorted(g.zones or [None], key=lambda z: used[z])
        reason, cpu = g.scale_reason or f"The group has {len(here)} servers and needs {g.desired_instances}", g.scale_cpu
        name = f"{g.name[:100]}-asg-{member_id[:8]}"
        body = {"name": name, "image": t.image_id, "flavor": t.flavor_id, "network": t.network_id, "networks": t.extra_network_ids, "security_groups": t.security_group_ids,
                "apart_from": [m.server_id for m in here if m.server_id],
                **{k: v for k, v in (("key_name", t.key_name), ("public_key", t.public_key), ("user_data", t.user_data), ("volume_size", t.volume_size), ("volume_type", t.volume_type)) if v}}
        db.add(own.ScalingGroupInstance(id=member_id, group_id=g.id, server_id="", server_name=name, status="creating", template_version=t.version, zone=zones[0]))
        db.commit()
    try:
        server = _make(hold, member_id, body, zones)
    except Failed as exc:
        if not exc.answered:   # compute may be making it: the upkeep looks for its name
            raise Failed(f"{exc}. The server is taken in when it appears", answered=False) from exc
        with own.SessionLocal() as db:
            hold.group(db)
            db.execute(delete(own.ScalingGroupInstance).where(own.ScalingGroupInstance.id == member_id))
            db.commit()
        raise
    _trying(hold, server["id"], _arrived, member_id, server, reason, cpu)
    return True


def _make(hold: Hold, member_id: str, body: dict, zones: list) -> dict:
    """In the first of the zones that has room."""
    for n, zone in enumerate(zones, 1):
        if n > 1:
            with own.SessionLocal() as db:
                hold.group(db)
                db.execute(update(own.ScalingGroupInstance).where(own.ScalingGroupInstance.id == member_id).values(zone=zone))
                db.commit()
        try:
            return hold.ask("POST", "compute", "/servers", {**body, **({"availability_zone": zone} if zone else {})}, timeout=50)
        except Failed as exc:
            if n == len(zones) or exc.status != 409 or "No valid host" not in str(exc):
                raise


def _arrived(hold: Hold, member_id: str, server: dict, reason: str, cpu: float | None = None) -> None:
    """Compute has the server: it becomes one of the group, and goes into the pool."""
    try:
        with own.SessionLocal() as db:
            g, m = hold.group(db), db.get(own.ScalingGroupInstance, member_id)
            count = _there(g)
            m.server_id, m.ip_address, m.port_id = server["id"], server.get("ip_address"), server.get("port_id")
            m.status = "joining" if g.load_balancer_pool_id else "active"
            _record(db, g.id, "scale_out", reason, server["id"], count, count + 1, cpu)
            db.commit()
    except Gone:
        ask(hold.headers, "DELETE", "compute", f"/servers/{path_ref(server['id'])}")
        raise
    _join(hold, member_id)


def _join(hold: Hold, member_id: str) -> None:
    with own.SessionLocal() as db:
        g, m = hold.group(db), db.get(own.ScalingGroupInstance, member_id)
        if m.status != "joining" or g.status == "deleting":
            return
        pool, port, server_id, address = g.load_balancer_pool_id, g.load_balancer_port, m.server_id, m.ip_address
    if not address:
        address = (hold.ask("GET", "compute", f"/servers/{path_ref(server_id)}") or {}).get("ip_address")
        if not address:
            raise Failed(f"the server {server_id} has no address yet")
    hold.ask("POST", "load-balancer", f"/pools/{path_ref(pool)}/members", {"address": address, "instance_id": server_id, **({"protocol_port": port} if port else {})})
    _mark(hold, member_id, "active", ip_address=address)


def _mark(hold: Hold, member_id: str, status: str, **more) -> None:
    with own.SessionLocal() as db:
        hold.group(db)
        db.execute(update(own.ScalingGroupInstance).where(own.ScalingGroupInstance.id == member_id).values(status=status, **more))
        db.commit()


# ---- one server less ----

def _shrink(hold: Hold, servers: dict) -> bool:
    """Let one server go, if there is one too many. A broken one goes first, then one of the fullest zone, of the fullest node, the newest."""
    with own.SessionLocal() as db:
        g = hold.group(db)
        here, ending = staying(g), g.status == "deleting"
        ready = [m for m in here if m.server_id]
        if not ready or (not ending and len(here) <= g.desired_instances):
            return False
        free = ready if ending else [m for m in ready if not servers.get(m.server_id, {}).get("locked")]
        if not free:
            hold.wrong.append("The servers that are left are locked")
            return False
        node = {m.id: servers.get(m.server_id, {}).get("host") for m in here}
        zones, nodes = Counter(m.zone for m in here), Counter(node.values())
        m = max(free, key=lambda m: (m.status == "error", zones[m.zone], nodes[node[m.id]], m.created_at))
        pool, reason, cpu = g.load_balancer_pool_id, "The scaling group is deleted" if ending else g.scale_reason or f"The group has {len(here)} servers and needs {g.desired_instances}", g.scale_cpu
        drains = bool(pool and g.drain_seconds and m.status == "active" and not ending)
        member_id, server_id = m.id, m.server_id
        m.status, m.leave_reason, m.leave_cpu = "draining" if drains else "deleting", reason, cpu
        m.leaves_at = _now() + timedelta(seconds=g.drain_seconds) if drains else None
        db.commit()
    if drains:
        try:
            hold.ask("PUT", "load-balancer", f"/pools/{path_ref(pool)}/members/{path_ref(server_id)}", {"weight": 0})
        except Failed as exc:
            log.warning("Scaling group %s: server %s still gets new connections: %s", hold.group_id, server_id, exc)
    else:
        _trying(hold, server_id, _leave, member_id)
    return True


def _leave(hold: Hold, member_id: str, gone: bool = False) -> None:
    """Out of the pool first, then away. Doing it twice does no harm."""
    with own.SessionLocal() as db:
        g, m = hold.group(db), db.get(own.ScalingGroupInstance, member_id)
        pool, server_id, reason, cpu = g.load_balancer_pool_id, m.server_id, m.leave_reason or "A removal that was interrupted", m.leave_cpu
    if pool:
        hold.ask("DELETE", "load-balancer", f"/pools/{path_ref(pool)}/members/{path_ref(server_id)}")
    if not gone:
        hold.ask("DELETE", "compute", f"/servers/{path_ref(server_id)}")
    with own.SessionLocal() as db:
        g = hold.group(db)
        count, here, counted = _there(g), len(staying(g)), db.get(own.ScalingGroupInstance, member_id).status not in LEAVING
        if gone and counted and here <= g.desired_instances:   # who deleted it wants one less
            g.desired_instances = max(g.min_instances, g.desired_instances - 1)
        db.execute(delete(own.ScalingGroupInstance).where(own.ScalingGroupInstance.id == member_id))
        _record(db, g.id, "lost" if gone else "scale_in", "The server no longer exists" if gone else reason, server_id, count, count - 1, None if gone else cpu)
        db.commit()


# ---- the end of a group ----

def delete_group(group_id: str, keep_servers: bool, user: dict | None = None) -> None:
    """Its servers go with it. What cannot go now is deleted by the upkeep; until then the group is `deleting`."""
    with own.SessionLocal() as db:
        g = _locked(db, group_id)
        if not g:
            return
        told = event(g, user, keep_servers=keep_servers) if g.status != "deleting" else None
        if keep_servers:
            db.delete(g)
        else:
            g.status = "deleting"
            for m in g.instances:
                m.leaves_at = None   # nobody waits for connections any more
        db.commit()
    if told:
        publish_event("scaling_group.delete", told)
    if not keep_servers:
        tend(group_id)


# ---- the upkeep of a member ----

def _tend_member(hold: Hold, servers, member_id, server_id, name, status, age, overdue) -> None:
    """Finish what was interrupted, and notice a server that is gone or broken."""
    if status == "creating":
        found = next((s for s in (servers or {}).values() if s["name"] == name and s["project_id"] == hold.project_id), None)
        if found:
            _arrived(hold, member_id, found, "A creation that was interrupted")
        elif servers is not None and age > MAKING:
            with own.SessionLocal() as db:
                hold.group(db)
                db.execute(delete(own.ScalingGroupInstance).where(own.ScalingGroupInstance.id == member_id))
                db.commit()
        return
    if status == "deleting" or (status == "draining" and overdue >= 0):
        _leave(hold, member_id)
        return
    broken = (servers or {}).get(server_id, {}).get("status")
    if broken == "DELETING":   # by somebody else
        _leave(hold, member_id, gone=True)
        return
    if servers is not None and server_id not in servers:
        there = hold.ask("GET", "compute", f"/servers/{path_ref(server_id)}")   # the list can be older than the server
        if there is None or there.get("status") == "DELETED":
            _leave(hold, member_id, gone=True)
            return
    if status == "joining":
        _join(hold, member_id)
        return
    if status != "draining" and broken and (broken == "ERROR") != (status == "error"):
        _mark(hold, member_id, "error" if broken == "ERROR" else "active")
