"""How the servers of a scaling group are, and the order in which they are replaced and renewed.

Nothing here changes a server: scaling.py asks, and does it while it holds the group.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field

from shared.internal import internal_headers

from . import scaling

log = logging.getLogger("orchestration-api")

CONFIRM = 60         # seconds that a server is broken before it is replaced
REACHED = 120        # the same for the health check of the pool: a server that starts again is away for a while
NODE = 600           # and for a node that does not answer: instance HA moves its servers elsewhere meanwhile
STARTING = 600       # seconds until a server that is still being built counts as broken


def short(host: str | None) -> str:
    return (host or "").split(".")[0]


# ---- what can be seen ----

@dataclass
class Seen:
    servers: dict[str, dict] | None                       # of the whole cloud by id; None: not known
    down: set[str] = field(default_factory=set)           # nodes that do not answer
    pool: dict[str, str] | None = None                    # operating_status by server id, when the pool has a health check that counts
    settled: float = 0                                    # seconds after which ONLINE of a new member says something

    def server(self, server_id: str) -> dict:
        return (self.servers or {}).get(server_id, {})

    def silent(self, host: str | None) -> bool:
        return short(host) in self.down


_nodes: tuple[float, set[str]] = (0.0, set())
_nodes_lock = threading.Lock()
_unheard = ""   # why nobody knows which nodes are silent; it is logged once


def nodes(age: float) -> set[str]:
    """The nodes that were forced down, and those that ha-api has not heard for a minute; up to `age` seconds old, for all groups."""
    global _nodes, _unheard
    with _nodes_lock:
        if not _nodes[0] or time.monotonic() - _nodes[0] >= age:
            down, why = set(), ""
            try:
                down |= {short(s["host"]) for s in (scaling.ask(internal_headers(), "GET", "compute", "/os-services") or {}).get("services", []) if s.get("forced_down")}
            except scaling.Failed as exc:
                log.warning("Scaling groups: nobody knows which nodes were forced down: %s", exc)
            try:
                heard = (scaling.ask(internal_headers(), "GET", "ha", "/internal/hosts") or {}).get("hosts", [])
                if not all(h["silent"] for h in heard):   # all of them: ha-api was away itself
                    down |= {short(h["host"]) for h in heard if h["silent"]}
            except scaling.Failed as exc:   # a cloud can do without ha-api
                why = str(exc)
            if why and why != _unheard:
                log.warning("Scaling groups: nobody knows which nodes are silent: %s", why)
            _nodes, _unheard = (time.monotonic(), down), why
        return _nodes[1]


def pool_health(answer: dict | None) -> tuple[dict[str, str] | None, float]:
    """The members of a pool by server; None without a health monitor, which would call all of them ONLINE."""
    monitor = (answer or {}).get("health_monitor")
    if not monitor:
        return None, 0
    return ({m["instance_id"]: m["operating_status"] for m in answer["members"] if m.get("instance_id")},
            monitor["delay"] * (monitor["max_retries"] + 1) + monitor["timeout"])


# ---- one server ----

def trouble(g, m, seen: Seen) -> tuple[str, int] | None:
    """What is wrong with a member, and for how many seconds that is borne. A server that a user stopped is not broken."""
    s = seen.server(m.server_id)
    if not s:
        return None
    if s["status"] == "ERROR":
        return "The server is in ERROR", CONFIRM
    if seen.silent(s.get("host")):
        return f"Its node {s['host']} does not answer", NODE
    age = scaling.since(m.created_at)
    if s["status"] == "BUILD" and age > STARTING + g.grace_seconds:
        return "The server did not start", CONFIRM
    if s["status"] == "ACTIVE" and seen.pool is not None and seen.pool.get(m.server_id) == "OFFLINE" and (m.ready_at or age > g.grace_seconds):
        return "It fails the health check of the load balancer", REACHED
    return None


def is_ready(g, m, seen: Seen) -> bool:
    """It works: the pool says so, or it has been running for the time that a new server gets."""
    if seen.server(m.server_id).get("status") != "ACTIVE" or m.status != "active":
        return False
    age = scaling.since(m.created_at)
    if seen.pool is not None:
        return seen.pool.get(m.server_id) == "ONLINE" and age >= seen.settled
    return age >= g.grace_seconds


def update(g, seen: Seen) -> None:
    """Write down in the members how they are."""
    if seen.servers is None:
        return
    for m in scaling.staying(g):
        if not m.server_id or not seen.server(m.server_id):
            continue
        wrong = trouble(g, m, seen)
        if wrong:
            m.problem, m.broken_since = wrong[0], m.broken_since or scaling._now()
            if m.status == "active" and (wrong[1] < NODE or scaling.since(m.broken_since) >= NODE):   # a node may be silent for a moment, and the server work all the same
                m.status = "error"
        elif m.broken_since or m.status == "error":
            m.problem = m.broken_since = None
            if m.status == "error":
                m.status = "active"
        if not wrong and not m.ready_at and is_ready(g, m, seen):
            m.ready_at = scaling._now()


# ---- the broken ones ----

def to_replace(g, seen: Seen) -> tuple[object | None, str | None]:
    """The broken member that goes now, or why none of those that should go does."""
    here = scaling.staying(g)
    if not g.replace_broken or g.status == "deleting" or seen.servers is None or len(here) > goal(g):
        return None, None
    broken = [m for m in here if m.broken_since]
    due = [m for m in broken if not m.protected and not seen.server(m.server_id).get("locked")
           and (wrong := trouble(g, m, seen)) and scaling.since(m.broken_since) >= wrong[1]]
    if not due:
        return None, None
    if len(broken) > 1 and 2 * len(broken) > len(here):
        return None, f"{len(broken)} of {len(here)} servers look broken. None is replaced: the reason is probably not in the servers"

    def starting(m) -> bool:
        if not m.replacement or m.ready_at or m.broken_since:
            return False
        return g.health_check != "server" or scaling.since(m.created_at) < CONFIRM or seen.server(m.server_id).get("status") != "ACTIVE"
    if max(0, g.desired_instances - len(here)) + sum(map(starting, here)) >= a_few(g):
        return None, None
    return min(due, key=lambda m: m.broken_since), None


def a_few(g) -> int:
    """How many servers of a group are changed at once."""
    return max(1, g.desired_instances // 10)


# ---- the old ones ----

def refreshing(g) -> bool:
    return bool(g.refresh) and g.refresh["status"] == "running" and g.status != "deleting"


def old(g) -> list:
    """The members that a refresh renews: not from the newest version of the template, and not kept as they are."""
    kept = set((g.refresh or {}).get("kept", ()))
    return [m for m in scaling.staying(g) if m.template_version != g.template_version and not m.protected and m.id not in kept]


def goal(g) -> int:
    """The servers that the group shall have now. A refresh makes a new one before an old one goes, as far as the maximum allows that."""
    if not refreshing(g):
        return g.desired_instances
    return g.desired_instances + min(g.refresh["at_once"], len(old(g)), max(0, g.max_instances - g.desired_instances))


def end(g, status: str, message: str | None) -> None:
    g.refresh = {**g.refresh, "status": status, "message": message and message[:255], "finished_at": scaling._now().isoformat()}


def next_old(g, seen: Seen):
    """One step of a refresh: the old member that goes now, or None. Ends the refresh when it is done or when a new server does not work."""
    if not refreshing(g) or seen.servers is None:
        return None
    here = scaling.staying(g)
    kept = [m.id for m in here if m.template_version != g.template_version and seen.server(m.server_id).get("locked")]
    if kept != g.refresh.get("kept", []):
        g.refresh = {**g.refresh, "kept": kept}
    olds, new = old(g), [m for m in here if m.template_version == g.template_version]
    if bad := next((m for m in new if m.status == "error" and not m.ready_at), None):
        end(g, "failed", f"The new server {bad.server_name} does not work: {bad.problem}")
        return None
    if not olds:
        if len(here) >= g.desired_instances and all(m.ready_at for m in new):
            left = len(here) - len(new)
            end(g, "done", f"{left} locked or protected server{' was' if left == 1 else 's were'} left as {'it is' if left == 1 else 'they are'}" if left else None)
        return None
    if len(here) > goal(g):   # the group gets smaller anyway
        return None
    working = {m.id for m in here if m.ready_at and not m.broken_since}
    few = min(g.refresh["at_once"], len(olds))
    floor = g.desired_instances if goal(g) > g.desired_instances else g.desired_instances - few
    m = min(olds, key=lambda m: (m.id in working, m.created_at))
    return m if len(working - {m.id}) >= floor else None
