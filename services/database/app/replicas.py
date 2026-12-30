"""Replicas of a database, the address of the group, and the change of its primary.

A group is a primary and the instances whose `primary_id` is its id. What goes on is on the row of the primary (`turn`), and every agent is told
its own part with each of its reports. So nothing depends on one database-api, and nothing is lost with a message.

A change of the primary: `ready` (the replica has heard of it) -> `freeze` (the primary stops, and says up to which change it got) -> `lead` (the
replica has every change up to there, and becomes the primary) -> the rows change places. Until the last step the old primary can go on. When the
primary is dead, `fence` takes the place of the first two: its server is powered off, and nobody can connect to it any more.

`m` is the module main: the models and the session.
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import or_, select, update

from shared.db_cloudinit import PORTS
from shared.internal import on_behalf_headers

from . import provision
from .provision import Failure, Stopped, _claim, _fail, _upd, _working

log = logging.getLogger("database-api")
MOST = 3
EVERY = 10                         # seconds between two reports of an agent
SLOW = timedelta(seconds=90)       # a step of a change of the primary, before that is given up
FENCING = timedelta(minutes=5)     # the thread that powers a server off is gone after that
TENDING = timedelta(minutes=2)     # and so is one that sets up the network of a group
BEHIND = 30                        # seconds: a replica that is further behind keeps the primary stopped for too long


def name(i) -> str:
    """Of its user and its slot on the primary; the agent has the same rule."""
    return "cloudx_replica_" + re.sub("[^0-9a-f]", "", i.id)[:8].ljust(8, "0")


def of(m, db, i) -> list:
    """The replicas of a primary."""
    return list(db.scalars(select(m.Instance).where(m.Instance.primary_id == i.id).order_by(m.Instance.created_at, m.Instance.id)))


def head_of(m, db, i, lock: bool = False):
    return db.get(m.Instance, i.primary_id or i.id, with_for_update=True if lock else None, populate_existing=lock)


def heard_of(i) -> bool:
    return bool(i.agent_seen_at) and i.agent_seen_at > datetime.utcnow() - timedelta(seconds=60)


def follows(i) -> bool:
    """A replica that can be read from."""
    said = i.member or {}
    return bool(i.primary_id and not i.fenced and i.status == "active" and heard_of(i) and not i.agent_error and said.get("role") == "replica" and said.get("connected"))


def state(i, head) -> str | None:
    """How the replication of a replica is."""
    said = i.member or {}
    if i.status in ("building", "deleting"):
        return None
    if head.turn and head.turn["to"] == i.id:
        return "promoting"
    if i.fenced or said.get("lost") or name(i) in ((head.member or {}).get("lost") or ()):
        return "rebuild"
    if i.status != "active" or not heard_of(i) or not said.get("role"):
        return "unknown"
    return "ok" if follows(i) else "error" if said.get("error") else "connecting"


# ── what each agent is told ──

def plan(m, db, i) -> tuple[dict | None, bool]:
    """The part of an instance in its group, and whether it is to ask again soon."""
    me = {"name": name(i), "port": PORTS[i.engine]}
    if i.fenced:
        return {**me, "role": "off"}, False
    head = head_of(m, db, i)
    others = [] if head is None else of(m, db, head)
    if head is None or not (others or head.balancer or head.member):
        return None, False
    turn = head.turn or {}
    # up to where the others have the changes: what they do not have, stays here for them
    me["keep"] = [(x.member or {}).get("position") for x in others if x is not i and not x.fenced]
    lead = {**me, "role": "primary", "turn": turn.get("id"), "replicas": [{"name": name(x), "hash": (x.member or {}).get("hash")} for x in [head, *others] if x is not i and not x.fenced]}
    if i is head:
        return ({**me, "role": "frozen", "turn": turn["id"]} if turn.get("stage") in ("freeze", "lead") else lead), bool(turn)
    if turn.get("stage") == "lead" and turn["to"] == i.id:
        return {**lead, "after": turn.get("after")}, True
    return {**me, "role": "replica", "host": head.ip}, bool(turn)


def heard(m, db, i) -> bool:
    """One step further with a change of the primary, by what an agent said just now. True when it is done."""
    if not (i.primary_id or i.turn):
        return False
    head, said = head_of(m, db, i, lock=True), i.member or {}
    turn = head and head.turn
    if not turn:
        return False
    mine = said.get("turn") == turn["id"]
    if turn["stage"] == "ready" and turn["to"] == i.id:
        head.turn = {**turn, "stage": "freeze", "at": datetime.utcnow().isoformat()}
    elif turn["stage"] == "freeze" and turn["to"] == i.id and not heard_of(head) and head.agent_seen_at < datetime.fromisoformat(turn["at"]):
        give_up(m, db, head, "the primary does not answer any more; ask again to go on without it")
    elif turn["stage"] == "freeze" and i is head and mine and said.get("role") == "frozen":
        head.turn = {**turn, "stage": "lead", "after": said.get("position"), "at": datetime.utcnow().isoformat()}
    elif mine and said.get("refused") and (i is head or turn["to"] == i.id):
        give_up(m, db, head, said["refused"])
    elif turn["stage"] == "lead" and turn["to"] == i.id and mine and said.get("role") == "primary":
        change_places(m, db, head, i)
        return True
    return False


def give_up(m, db, head, why: str) -> None:
    to = db.get(m.Instance, head.turn["to"])
    if to:
        to.error = f"not promoted: {why}"[:300]
    head.turn = None
    log.warning("database %s: %s was not promoted: %s", head.id, to and to.id, why)


def change_places(m, db, old, new) -> None:
    """What belongs to the group goes to its new primary: the address, the backups, and the logs for a point in time, which begin anew."""
    for x in of(m, db, old):
        x.primary_id = None if x is new else new.id
    old.primary_id, old.turn, new.error = new.id, None, None
    new.balancer, old.balancer = old.balancer, None
    new.backup_every_hours, new.backup_keep, old.backup_every_hours, old.backup_keep = old.backup_every_hours, old.backup_keep, None, None
    for table in (m.Backup, m.LogSeries):
        db.execute(update(table).where(table.instance_id == old.id).values(instance_id=new.id))
    if old.log_series:
        series, new.keep_days = db.get(m.LogSeries, old.log_series), old.keep_days
        m._new_series(db, new, series.bucket_id)
        old.log_series = old.keep_days = None


# ── the change of the primary, as it is asked for ──

def _place(position: str | None) -> int:
    """A position as a number, to compare those of one group."""
    if not position:
        return 0
    if "/" in position:
        a, b = position.split("/")
        return (int(a, 16) << 32) + int(b, 16)
    return sum(int(x.split("-")[2]) for x in position.split(","))


def answers(head) -> bool:
    return head.status == "active" and heard_of(head) and not head.agent_error


def may_lose(i, head) -> int | None:
    """Of how many seconds changes can be missing, when the primary is dead. None: not known."""
    if answers(head) or (head.turn and not head.fenced and head.turn["stage"] != "fence"):   # it is stopped for a change that loses nothing
        return 0
    last = (head.member or {}).get("at")
    if not last or not i.synced_at:
        return None
    return max(0, round((datetime.fromisoformat(last) + timedelta(seconds=EVERY) - i.synced_at).total_seconds()))


def silent(i) -> bool:
    return not heard_of(i)


def promote(m, db, i, headers: dict, accept_loss: bool) -> None:
    """Begin. What is wrong is said now when it is known now, else on the instance."""
    head = head_of(m, db, i, lock=True)
    db.refresh(i)
    others = of(m, db, head)
    stuck = head.turn and head.turn["stage"] == "lead" and next((x for x in others if x.id == head.turn["to"] and silent(x)), None)
    if head.turn and not stuck:
        raise HTTPException(409, "The primary is being changed already")
    if stuck:   # it may be the primary by now, or not: nobody knows
        if i is stuck:
            raise HTTPException(409, "This replica does not answer; promote another one, or the primary of before")
        dead, after = stuck, head.turn.get("after")
    elif i is head:
        raise HTTPException(409, "It is the primary")
    else:
        dead, after = None if answers(head) else head, None
    if i is not head:
        if i.fenced or i.status != "active" or silent(i) or i.agent_error or (i.member or {}).get("role") != "replica":
            raise HTTPException(409, f"The replica cannot become the primary now: it is {i.status}, and its replication {state(i, head)}")
        lag = (i.member or {}).get("lag")
        if not dead and (not follows(i) or lag is None or lag > BEHIND):
            raise HTTPException(409, f"The replica is {'not connected to the primary' if lag is None else f'{lag:g} seconds behind'}; wait until it has caught up")
        ahead = [x.name for x in others if x is not i and x is not stuck and heard_of(x) and _place((x.member or {}).get("position")) > _place((i.member or {}).get("position"))]
        if dead and not stuck and ahead:
            raise HTTPException(409, f"{ahead[0]} has more of the changes of the primary: promote that one")
        if dead and not stuck and not accept_loss:
            lost = may_lose(i, head)
            raise HTTPException(409, "The primary does not answer, so its last changes cannot be fetched: those of " + ("an unknown time" if lost is None else f"up to {lost} seconds")
                                + " can be lost. With accept_loss its server is powered off, and the replica becomes the primary without them")
    head.turn = {"id": uuid.uuid4().hex, "to": i.id, "stage": "fence" if dead else "ready", "after": after, "at": datetime.utcnow().isoformat()}
    i.error = None
    db.commit()
    if dead:
        m.run_async(fence, m, head.id, dead.id, i.id, m.make_api(headers))


def fence(m, hid: str, dead_id: str, to: str, api) -> None:
    """Make sure that a server that does not answer is no primary any more: it is off, and nobody can connect to it."""
    inner = m.make_api(m.internal_headers())
    try:
        with m.SessionLocal() as db:
            dead = db.get(m.Instance, dead_id)
            srv, sg, done = dead.server_id, dead.sg_id, dead.fenced
        if not done:
            _power_off(api, inner, srv)
            for r in inner.call("net", "GET", f"/security-groups/{sg}").get("rules", ()):
                if r["direction"] == "ingress":
                    inner.call("net", "DELETE", f"/security-group-rules/{r['id']}", ok=(200, 204, 404))
        with m.SessionLocal() as db:
            head, dead = db.get(m.Instance, hid, with_for_update=True), db.get(m.Instance, dead_id)
            if not head.turn or head.turn["stage"] != "fence":
                return
            dead.fenced, dead.rules, dead.error = True, None, "it was replaced as the primary while it did not answer: rebuild it as a replica, or delete it"
            # back to the primary of before, which was only stopped: it goes on
            head.turn = None if to == hid else {**head.turn, "stage": "lead", "at": datetime.utcnow().isoformat()}
            db.commit()
    except Exception as exc:  # best-effort: it is said on the replica, and the primary stays what it was
        log.error("database %s: not fenced: %s", dead_id, exc)
        with m.SessionLocal() as db:
            head = db.get(m.Instance, hid, with_for_update=True)
            if head.turn and head.turn["stage"] == "fence":
                give_up(m, db, head, str(exc))
                db.commit()


def _power_off(api, inner, srv: str) -> None:
    def now():
        return next((s for s in inner.call("compute", "GET", "/internal/servers")["servers"] if s["id"] == srv), None)
    server = now()
    if server is None or server["status"] == "SHUTOFF":
        return
    short = lambda h: (h or "").split(".")[0]   # noqa: E731
    host = server.get("host")
    if any(short(s["host"]) == short(host) and s["forced_down"] for s in inner.call("compute", "GET", "/os-services")["services"]):
        return   # CloudX or an operator made sure that this node is off
    try:
        fresh = (datetime.utcnow() - timedelta(seconds=60)).isoformat()
        there = {short(n["host"]) for n in inner.call("placement", "GET", "/compute_nodes")["compute_nodes"] if (n["last_seen"] or "") > fresh}
    except Failure as exc:
        log.warning("nobody knows which nodes are there: %s", exc)
        there = {short(host)}
    if short(host) not in there:   # it would stay STOPPING, and no other node could take it over
        raise Failure(f"its server could not be powered off, because the node {host} does not answer. When the node is off for certain, an operator can say so "
                      f"(forced_down); with instance HA a protected server comes back on another node by itself")
    api.call("compute", "POST", f"/servers/{srv}/stop", {"force": True})   # it does not answer, and must not go on for a moment either

    def off():
        status = (now() or {"status": "SHUTOFF"})["status"]
        if status == "ERROR":
            raise Failure("its server could not be powered off: it is in ERROR")
        return status == "SHUTOFF"

    provision.wait(off, provision.TIMEOUT["step"], "the server of the primary to be off")


# ── making one ──

def make(m, iid: str, api, spec: dict) -> None:
    """A server with a copy of the volume of the primary, which then gets every change from it. Also for one that is made again."""
    sf, Inst = m.SessionLocal, m.Instance
    if not (me := _claim(sf, Inst, iid, ("building",))):
        return
    with _working(sf, Inst, iid, me):
        try:
            if spec.get("again"):
                provision.clear(sf, Inst, iid, api)
            hid, volume, apart = _copy_from(m, iid)
            copy = api.call("block", "POST", f"/volumes/{volume}/backup", {"name": f"db-{iid[:8]}-replica"})["id"]
            _upd(sf, Inst, iid, copy_id=copy)
            done = provision.wait(lambda: (lambda x: x if x["status"] in ("available", "error") else None)(api.call("block", "GET", f"/backups/{copy}")), provision.TIMEOUT["backup"], "the copy of the primary")
            if done["status"] == "error":
                raise Failure(f"the primary could not be copied: {done.get('error') or 'see the volume'}")
            provision._build(sf, Inst, iid, api, {**spec, "backup_volume_id": copy, "restore": True, "replica": True, "apart_from": apart, "joined": lambda: tend(m, hid)})
        except Stopped:
            log.info("replica %s: not built any further", iid)
        except Exception as exc:  # best-effort: record the failure on the row; delete and rebuild clean up
            _fail(sf, Inst, iid, exc, unless=("deleting",))
        finally:
            forget_copy(sf, Inst, iid, api)
    with sf() as db:
        i = db.get(Inst, iid)
        hid = i and i.primary_id
    if hid:
        tend(m, hid)


def forget_copy(sf, Inst, iid: str, api) -> None:
    with sf() as db:
        row = db.get(Inst, iid)
        copy = row and row.copy_id
    if copy:
        try:
            api.call("block", "DELETE", f"/backups/{copy}", ok=(200, 202, 204, 404))
            _upd(sf, Inst, iid, copy_id=None)
        except Failure as exc:   # the id stays on the row: it is deleted with the instance
            log.warning("replica %s: its copy %s was not deleted: %s", iid, copy, exc)


def _copy_from(m, iid: str) -> tuple[str, str, list]:
    """Wait until the primary keeps the changes that the copy will not have."""
    def kept():
        with m.SessionLocal() as db:
            i = db.get(m.Instance, iid)
            if not i or i.status != "building":
                raise Stopped
            head = db.get(m.Instance, i.primary_id)
            if head and head.status == "active" and name(i) in ((head.member or {}).get("ready") or ()):
                return head.id, head.volume_id, [x.server_id for x in [head, *of(m, db, head)] if x.server_id and x is not i]
            why.append(((head.member or {}).get("error") or head.agent_error) if head else "it is gone")
        return None
    why = []
    try:
        return provision.wait(kept, provision.TIMEOUT["step"], "the primary to keep what a replica needs")
    except Failure as exc:
        raise Failure(f"{exc}{f': {why[-1]}' if why and why[-1] else ''}") from None


# ── the network of a group ──

class Moved(Exception):
    """It is no primary any more."""


def _as_project(project_id: str) -> dict:
    return {"sub": "database", "username": "database", "role": "member", "roles": ["member"], "project_id": project_id, "scope_type": "project"}


def tend(m, hid: str) -> None:
    """Who may connect to whom, the load balancer, and who gets its connections: looks at what there is, and changes what differs."""
    now = datetime.utcnow()
    with m.SessionLocal() as db:
        if not db.execute(update(m.Instance).where(m.Instance.id == hid, m.Instance.primary_id.is_(None), m.Instance.status != "deleting", or_(
                m.Instance.tended_at.is_(None), m.Instance.tended_at < now - TENDING)).values(tended_at=now)).rowcount:
            return
        db.commit()
    try:
        _tend(m, hid)
    except Moved:
        log.info("database %s is no primary any more", hid)
    except Exception as exc:  # best-effort: it is said on the instance, and done again in 30 seconds
        log.warning("database %s: its group: %s", hid, exc)
        _save(m, hid, error=str(exc)[:300])
    finally:
        _upd(m.SessionLocal, m.Instance, hid, tended_at=None)


def _save(m, hid: str, **kw) -> None:
    with m.SessionLocal() as db:
        head = db.get(m.Instance, hid, with_for_update=True)
        if not head or head.primary_id:
            raise Moved
        head.balancer = {**(head.balancer or {}), **kw}
        db.commit()


GONE = "its load balancer was deleted; another one is made"


def _tend(m, hid: str) -> None:
    with m.SessionLocal() as db:
        head = db.get(m.Instance, hid)
        others = of(m, db, head)
        if not others and not head.balancer and not head.rules:
            return
        api, port, network, vm = m.make_api(on_behalf_headers(_as_project(head.project_id))), PORTS[head.engine], head.network_id, {}
        group = [x for x in [head, *others] if x.sg_id and not x.fenced and x.status != "deleting"]
        rules = {x.id: (x.sg_id, dict(x.rules or {}), {f"{y.ip}/32" for y in group if y is not x and y.ip}) for x in group}
        for x in [head, *others]:
            if x.server_id and x.ip:
                vm[x.id] = [x.server_id, x.ip]
        readers = [x.id for x in others if follows(x) and x.id in vm]
        b, busy = dict(head.balancer or {}), bool(head.turn)
    for iid, (sg, have, want) in rules.items():
        for ip in want - have.keys():
            have[ip] = api.call("net", "POST", f"/security-groups/{sg}/rules", {"direction": "ingress", "protocol": "tcp", "port_min": port, "port_max": port, "remote_ip_prefix": ip})["id"]
            _upd(m.SessionLocal, m.Instance, iid, rules=dict(have))
        for ip in have.keys() - want:
            api.call("net", "DELETE", f"/security-group-rules/{have.pop(ip)}", ok=(200, 204, 404))
            _upd(m.SessionLocal, m.Instance, iid, rules=dict(have))
    if busy or not (b.get("lb") or readers) or hid not in vm:
        return
    if not b.get("lb"):
        its = f"db-{hid[:8]}"
        lb = next((x for x in api.call("lb", "GET", f"/load-balancers?name={its}")["load_balancers"] if x["provisioning_status"] != "PENDING_DELETE"), None) or \
            api.call("lb", "POST", "/load-balancers", {"name": its, "lb_type": "NLB", "vip_network_id": network})
        if not lb["vip_address"]:   # asked for before, and nobody waited for the answer
            raise RuntimeError("its load balancer is being made")
        b = {"lb": lb["id"], "vip": lb["vip_address"], "pools": {}, "members": {}, "error": b.get("error")}
        _save(m, hid, **b)
    for kind, at in (("write", port), ("read", port + 1)):
        if kind not in b["pools"]:
            if (there := api.call("lb", "GET", f"/load-balancers/{b['lb']}/listeners", ok=(200, 404))) is None:
                return _save(m, hid, lb=None, vip=None, error=GONE)
            ls = next((x for x in there["listeners"] if x["protocol_port"] == at), None) or \
                api.call("lb", "POST", f"/load-balancers/{b['lb']}/listeners", {"name": kind, "protocol": "TCP", "protocol_port": at})
            pool = ls.get("default_pool_id") or api.call("lb", "POST", f"/listeners/{ls['id']}/pools", {"name": kind, "protocol_port": port})["id"]
            b["pools"] = {**b["pools"], kind: pool}
            _save(m, hid, pools=b["pools"])
        want = {srv: ip for srv, ip in (vm[x] for x in ([hid] if kind == "write" else readers or [hid]))}
        have = dict(b["members"].get(kind, {}))
        for srv in want.keys() - have.keys():
            if api.call("lb", "POST", f"/pools/{b['pools'][kind]}/members", {"address": want[srv], "protocol_port": port, "instance_id": srv}, ok=(200, 201, 404)) is None:
                return _save(m, hid, lb=None, vip=None, error=GONE)
            have[srv] = want[srv]
            b["members"] = {**b["members"], kind: dict(have)}
            _save(m, hid, members=b["members"])
        for srv in have.keys() - want.keys():
            api.call("lb", "DELETE", f"/pools/{b['pools'][kind]}/members/{srv}", ok=(200, 204, 404))
            del have[srv]
            b["members"] = {**b["members"], kind: dict(have)}
            _save(m, hid, members=b["members"])
    if b.get("error"):
        _save(m, hid, error=None)


def tend_groups(m) -> None:
    """Every 30 seconds: changes of a primary that got stuck, and the network of every group."""
    now = datetime.utcnow()
    with m.SessionLocal() as db:
        heads = [i.id for i in db.scalars(select(m.Instance).where(m.Instance.primary_id.is_(None))) if i.balancer or i.turn or i.rules or i.member]
        for hid in heads:
            head = db.get(m.Instance, hid, with_for_update=True)
            turn = head and head.turn
            if turn and now - datetime.fromisoformat(turn["at"]) > {"fence": FENCING}.get(turn["stage"], SLOW):
                if turn["stage"] != "lead":   # after that the replica may be the primary already
                    give_up(m, db, head, {"ready": "the replica did not answer", "freeze": "the primary did not stop in time", "fence": "database-api was restarted; ask again"}[turn["stage"]])
                elif to := db.get(m.Instance, turn["to"]):
                    to.error = "it has not become the primary yet; when it does not answer, promote another one, or the primary of before"
            db.commit()
    for hid in heads:
        tend(m, hid)


def dissolve(sf, Inst, iid: str, api) -> None:
    """The address goes with the last of a group."""
    def rest():
        """What the thread that sets up the network noted; it does not begin again, as the instance is being deleted."""
        with sf() as db:
            i = db.get(Inst, iid)
            if i.tended_at and i.tended_at > datetime.utcnow() - TENDING:
                return None
            return i.balancer or {}, i.tended_at
    b, lost = provision.wait(rest, TENDING.total_seconds() + 10, "the network of its group to be set up")
    if not b and not lost:
        return
    # without an id: it was asked for, and nobody waited for the answer, or that thread went with its controller
    for lb in [b["lb"]] if b.get("lb") else [x["id"] for x in api.call("lb", "GET", f"/load-balancers?name=db-{iid[:8]}")["load_balancers"]]:
        api.call("lb", "DELETE", f"/load-balancers/{lb}", ok=(200, 202, 204, 404))
    _upd(sf, Inst, iid, balancer=None)


def told(i, head, said: dict, now: datetime) -> dict:
    """What an agent said, as it is kept: when, and for a replica up to when it has every change for certain. A replica does not notice at once
    that its primary hangs, so its own word is not enough: it has to have what the primary said last."""
    new = {"member": {**said, "at": now.isoformat()}}
    last = head and head.member or {}
    if last.get("position") and said.get("position"):
        at = datetime.fromisoformat(last["at"])
        if _place(said["position"]) < _place(last["position"]):
            at = min(at, now - timedelta(seconds=said["lag"])) if said.get("lag") else None
        if at and (i.synced_at is None or at > i.synced_at):
            new["synced_at"] = at
    return new
