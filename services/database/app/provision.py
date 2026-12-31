"""Create and delete database instances by calling the other CloudX APIs with the caller's own token.

Each created resource id is saved on the row right away, so a crash or failure leaves a record that delete can clean up.
ponytail: one thread per request, no queue; rows whose thread is gone are marked as error by main.sweep (documented).
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta

import requests
from fastapi import HTTPException
from sqlalchemy import or_, text, update

from shared import catalog
from shared.db import database_away
from shared.db_cloudinit import PORTS, READY, render, verifier
from shared.db_validate import check_cidr
from shared.events import about
from shared.refs import path_ref

log = logging.getLogger("database-api")
SERVICES = {"net": "network", "compute": "compute", "block": "volume", "file": "file-store", "container": "container", "object": "object-store", "lb": "load-balancer", "placement": "placement"}
POLL = 5  # seconds between status polls (tests set 0)
TIMEOUT = {"vm": 900, "container": 300, "step": 300, "backup": 3600, "recover": 6 * 3600}
IMAGES = {"postgresql": "postgres:16", "mariadb": "mariadb:11"}
CONTAINER_ENV = {
    "postgresql": lambda pw: {"POSTGRES_PASSWORD": verifier("postgresql", pw), "PGDATA": "/var/lib/postgresql/data/pgdata"},
    "mariadb": lambda pw: {"MARIADB_ROOT_PASSWORD_HASH": verifier("mariadb", pw), "MARIADB_ROOT_HOST": "%"},
}
DATA_PATH = {"postgresql": "/var/lib/postgresql/data", "mariadb": "/var/lib/mysql"}
INIT_DONE = {"postgresql": "init process complete", "mariadb": "init process done"}  # the ready line only counts after this (the init server prints it too); logs are tail-capped, so no counting

BEAT = 15                       # seconds between two signs of life of a thread
LOST = timedelta(minutes=2)     # after which its work is taken for abandoned
AWAY = 120   # seconds that a build waits for a service or a PostgreSQL that does not answer: a controller goes and another one takes over

AGAIN = "the change did not end, ask for it again: "   # how the error of such an instance begins

_rpc = None

def publish_event(event_type: str, payload: dict) -> None:
    """Never raises: a broker that is away does not fail a database."""
    global _rpc
    try:
        if _rpc is None:
            from shared.rpc import RPCClient
            _rpc = RPCClient()
        _rpc.publish_event(event_type, payload)
    except Exception as exc:
        log.warning("event %s not sent: %s", event_type, exc)

def event(i, current: dict | None = None, **more) -> dict:
    """The payload of an event about an instance, or about a backup of one; make it before the commit."""
    backup = hasattr(i, "volume_backup_id")
    return {"database_id": i.instance_id if backup else i.id, **({"backup_id": i.id} if backup else {}), "name": i.name, "engine": i.engine, **about(i.project_id, current), **more}

class Failure(RuntimeError):
    pass

class Away(Failure):
    """A service does not answer, or cannot now."""

class Stopped(Exception):
    """The instance is not to be built any more: it is being deleted, or was given up."""

class Api:
    def __init__(self, headers: dict):
        self.headers = headers

    def call(self, svc, method, path, body=None, ok=(200, 201, 202, 204)):
        try:
            r = requests.request(method, catalog.url(SERVICES[svc]) + path, headers=self.headers, json=body, timeout=60)
        except requests.RequestException as exc:
            raise Away(f"{method} {svc}{path}: {type(exc).__name__}, the service does not answer") from None
        if r.status_code in (404, 409) and r.status_code in ok:
            return None
        if r.status_code not in ok:
            raise (Away if r.status_code >= 500 else Failure)(f"{method} {svc}{path} -> {r.status_code} {r.text[:150]}")
        return r.json() if r.content else {}

def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()

def wait(fn, timeout: float, what: str):
    end, since = time.monotonic() + timeout, None
    while True:
        try:
            r, since = fn(), None
        except Exception as exc:
            since = since or time.monotonic()
            if not (isinstance(exc, Away) or database_away(exc)) or time.monotonic() - since > AWAY:
                raise
            log.warning("still waiting for %s: %s", what, exc)
            r = None
        if r:
            return r
        if time.monotonic() >= end:
            raise Failure(f"timed out waiting for {what}")
        time.sleep(POLL)

def _seg(ref) -> str:
    """A request value as one URL path segment; a refused value fails the instance like any other build error."""
    try:
        return path_ref(str(ref))
    except HTTPException as exc:
        raise Failure(str(exc.detail)) from None

def _upd(sf, Inst, iid, **kw):
    with sf() as db:
        row = db.get(Inst, iid)
        if row:
            for k, v in kw.items():
                setattr(row, k, v)
            db.commit()

def reads(bid: str) -> str:
    """How the `worker` of an instance ends while it is made from this backup."""
    return f"@{bid}"

def _claim(sf, Model, rid: str, statuses: tuple, reading: str = "") -> str | None:
    """Become the one thread that works on a row; None while another one does, or when its status is not one of these.
    `reading` is what the request already put there: it holds the backup until this thread does."""
    me, now = secrets.token_hex(8) + reading, datetime.utcnow()
    with sf() as db:
        got = db.execute(update(Model).where(Model.id == rid, Model.status.in_(statuses),
                                             or_(Model.worker.is_(None), Model.worker == reading, Model.beat_at.is_(None), Model.beat_at < now - LOST)).values(worker=me, beat_at=now))
        db.commit()
    return me if got.rowcount else None

@contextmanager
def _working(sf, Model, rid: str, me: str):
    """Say every 15 seconds that this thread is there, and give the row back at the end."""
    done = threading.Event()

    def say(**kw):
        with sf() as db:
            db.execute(update(Model).where(Model.id == rid, Model.worker == me).values(beat_at=datetime.utcnow(), **kw))
            db.commit()

    def beat():
        while not done.wait(BEAT):
            try:
                say()
            except Exception as exc:  # the database is away for a moment
                log.warning("%s: no sign of life: %s", rid, exc)
    t = threading.Thread(target=beat, daemon=True)
    t.start()
    try:
        yield
    finally:
        done.set()
        t.join()
        say(worker=None)

def _fail(sf, Inst, iid, exc, unless: tuple = ()):
    log.error("database %s: %s", iid, exc)
    with sf() as db:
        db.execute(update(Inst).where(Inst.id == iid, Inst.status.not_in(unless)).values(status="error", error=str(exc)[:300]))
        db.commit()
        row = db.get(Inst, iid)
        failed = event(row, reason=row.error) if row and row.status == "error" else None
    if failed:
        publish_event("database.error", failed)

def backup_watch(sf, Backup, bid: str, api) -> None:
    """Follow the block-store backup until it is available or failed."""
    if not (me := _claim(sf, Backup, bid, ("creating",))):
        return
    with _working(sf, Backup, bid, me):
        _follow(sf, Backup, bid, api)

def _follow(sf, Backup, bid, api):
    with sf() as db:
        row = db.get(Backup, bid)
        vb, about_it = row.volume_backup_id, event(row)
    error = None
    try:
        d = wait(lambda: (lambda x: x if x["status"] in ("available", "error") else None)(api.call("block", "GET", f"/backups/{vb}")),
                 TIMEOUT["backup"], "the volume backup")
        error = (d.get("error") or "backup failed") if d["status"] == "error" else None
    except Exception as exc:  # best-effort: record on the row; the user can delete the backup and retry
        error = str(exc)[:300]
    with sf() as db:   # what is in the copy was written before now; the logs have the time of the server, whose clock can differ
        ahead = db.scalar(text("SELECT seen FROM db_instances WHERE id = :i"), {"i": about_it["database_id"]})
    ahead = ((json.loads(ahead) if isinstance(ahead, str) else ahead) or {}).get("ahead", 0)
    _upd(sf, Backup, bid, status="error" if error else "available", error=error, from_at=(datetime.utcnow() + timedelta(seconds=ahead + 1)).replace(microsecond=0))
    if error:
        publish_event("database.backup.error", {**about_it, "reason": error})

def build(sf, Inst, iid: str, api, s: dict) -> None:
    if not (me := _claim(sf, Inst, iid, ("building",), reads(s["backup_id"]) if s.get("backup_id") else "")):
        return   # deleted before it began
    with _working(sf, Inst, iid, me):
        try:
            _build(sf, Inst, iid, api, s)
        except Stopped:
            log.info("database %s: not built any further", iid)
        except Exception as exc:  # best-effort: record the failure on the row; delete cleans the partial resources
            _fail(sf, Inst, iid, exc, unless=("deleting",))

def _build(sf, Inst, iid, api, s):
    def wanted():
        with sf() as db:
            row = db.get(Inst, iid)
            if not row or row.status in ("deleting", "error"):
                raise Stopped

    def up(**kw):   # what was made is written down in any case: the delete that waits for this thread removes it
        _upd(sf, Inst, iid, **kw)
        wanted()

    def wait_for(fn, timeout, what):
        return wait(lambda: wanted() or fn(), timeout, what)
    name, engine, port = f"db-{iid[:8]}", s["engine"], PORTS[s["engine"]]
    cidr = s["allowed_cidr"]
    if not cidr:
        net = api.call("net", "GET", f"/networks/{_seg(s['network_id'])}")
        cidr = api.call("net", "GET", f"/subnets/{net['subnets'][0]}")["cidr"]
    cidr = check_cidr(cidr)
    sg = api.call("net", "POST", "/security-groups", {"name": name, "description": "database instance"})
    up(sg_id=sg["id"], allowed_cidr=cidr)
    rules = f"/security-groups/{sg['id']}/rules"
    api.call("net", "POST", rules, {"direction": "ingress", "protocol": "tcp", "port_min": port, "port_max": port,
                                    "remote_ip_prefix": cidr})
    api.call("net", "POST", rules, {"direction": "egress", "protocol": "any", "remote_ip_prefix": "0.0.0.0/0"})
    if s["backend"] == "container":
        c = api.call("container", "POST", "/containers", {
            "name": name, "image": IMAGES[engine], "network_id": s["network_id"], "cpu": s["cpu"],
            "memory_mb": s["memory_mb"], "env": CONTAINER_ENV[engine](s["password"]), "data_path": DATA_PATH[engine],
            "security_group_ids": [sg["id"]]})
        up(container_id=c["id"])

        def container_up():
            d = api.call("container", "GET", f"/containers/{c['id']}")
            if d["status"] == "error":
                raise Failure(f"container failed: {d.get('error')}")
            if d["status"] != "running":
                return None
            logs = api.call("container", "GET", f"/containers/{c['id']}/logs")["logs"]
            i = logs.rfind(INIT_DONE[engine])
            return d if i >= 0 and READY[engine] in logs[i:] else None
        d = wait_for(container_up, TIMEOUT["container"], "the database container")
        with sf() as db:
            db.execute(update(Inst).where(Inst.id == iid, Inst.status == "building").values(ip=d["ip"], status="active", ready_at=datetime.utcnow()))
            db.commit()
            made = event(db.get(Inst, iid), change="active")
        publish_event("database.update", made)
        return
    storage, nfs, vol, share_id = s["storage"], None, None, None

    def volume_there():
        d = api.call("block", "GET", f"/volumes/{vol['id']}")
        if d["status"] == "error":
            raise Failure(f"the volume failed: {d.get('error') or 'see the volume'}")
        return d["status"] == "available"
    if storage == "block":
        if s.get("backup_volume_id"):  # restore: the data volume comes from the backup, not an empty one
            vol = api.call("block", "POST", f"/backups/{_seg(s['backup_volume_id'])}/restore", {"name": name})
            up(volume_id=vol["id"])
            wait_for(volume_there, TIMEOUT["backup"], "the restored volume")
        else:
            vol = api.call("block", "POST", "/volumes", {"name": name, "size_gb": s["size_gb"]})
            up(volume_id=vol["id"])
    elif storage == "file":
        sn = api.call("file", "POST", "/share-networks", {"name": name, "network_id": s["network_id"]})
        up(share_net_id=sn["id"])
        sn = wait_for(lambda: (lambda d: d if d["status"] == "active" else None)(api.call("file", "GET", f"/share-networks/{sn['id']}")),
                  TIMEOUT["step"], "the share network")
        sh = api.call("file", "POST", "/shares", {"name": name, "size_gb": s["size_gb"], "share_network_id": sn["id"]})
        share_id = sh["id"]
        up(share_id=share_id)
        wait_for(lambda: api.call("file", "GET", f"/shares/{share_id}")["status"] == "available", TIMEOUT["step"], "the share")
        nfs = f"{sn['ip']}:/{share_id}"
    token = secrets.token_urlsafe(24)
    up(token_hash=token_hash(token))
    user_data = render(engine, storage, s.get("password"), f"{s['public_url']}/internal/db-agent/{iid}", token, cidr=cidr, nfs=nfs, restore=bool(s.get("restore")),
                       recover=bool(s.get("recover")), replica=bool(s.get("replica")))
    srv = api.call("compute", "POST", "/servers", {"name": name, "image": s["image"], "flavor": s["flavor"],
                                                   "network": s["network_id"], "security_groups": [sg["id"]],
                                                   "user_data": user_data, **({"apart_from": s["apart_from"]} if s.get("apart_from") else {})})
    up(server_id=srv["id"])

    def server_active():
        d = api.call("compute", "GET", f"/servers/{srv['id']}")
        if d["status"] == "ERROR":
            raise Failure("server went to ERROR")
        return d if d["status"] == "ACTIVE" and d.get("ip_address") else None
    d = wait_for(server_active, TIMEOUT["vm"], "the server")   # its image may have to be copied first
    up(ip=d["ip_address"])
    if s.get("joined"):   # its primary lets it in from now on
        s["joined"]()
    if vol:
        wait_for(volume_there, TIMEOUT["step"], "the volume")
        api.call("block", "POST", f"/volumes/{vol['id']}/attach", {"server": srv["id"]})
    if share_id:
        r = api.call("file", "POST", f"/shares/{share_id}/access", {"to": d["ip_address"], "level": "rw"})
        up(rule_id=r["id"])

    def ready():
        with sf() as db:
            if db.get(Inst, iid).status == "active":
                return True
        if api.call("compute", "GET", f"/servers/{srv['id']}")["status"] == "ERROR":
            raise Failure("server went to ERROR")
        return False
    wait_for(ready, TIMEOUT["recover" if s.get("recover") else "vm"], "the database to report ready")

def change(sf, Inst, iid: str, api, was: str, flavor: str | None, size: int | None) -> None:
    """Another flavor, a larger volume, or both. Every step looks first, so the same can be asked again when it was interrupted."""
    if not (me := _claim(sf, Inst, iid, ("updating",))):
        return
    with sf() as db:
        row = db.get(Inst, iid)
        srv, vol, about_it = row.server_id, row.volume_id, event(row)

    def server(*want):
        d = api.call("compute", "GET", f"/servers/{srv}")
        if d["status"] == "ERROR":
            raise Failure("server went to ERROR")
        return d if d["status"] in want else None

    def volume():
        return api.call("block", "GET", f"/volumes/{vol}")

    def stop():
        if server("ACTIVE"):
            api.call("compute", "POST", f"/servers/{srv}/stop")
        wait(lambda: server("SHUTOFF"), TIMEOUT["step"], "the server to stop")

    def start():
        wait(lambda: server("SHUTOFF", "ACTIVE"), TIMEOUT["step"], "the server")
        if server("SHUTOFF"):
            api.call("compute", "POST", f"/servers/{srv}/start")
        wait(lambda: server("ACTIVE"), TIMEOUT["step"], "the server to start")

    def as_it_was():
        """The volume attached, which only a server that runs takes, and the server running when it ran."""
        if server("VERIFY_RESIZE"):
            api.call("compute", "POST", f"/servers/{srv}/confirmResize")
        if vol and volume()["status"] == "available":
            start()
            api.call("block", "POST", f"/volumes/{vol}/attach", {"server": srv})
            wait(lambda: volume()["status"] == "in-use", TIMEOUT["step"], "the volume to be attached")
        (start if was == "active" else stop)()

    with _working(sf, Inst, iid, me):
        error = None
        try:
            if size and volume()["size_gb"] < size:
                stop()
                if volume()["status"] == "in-use":
                    api.call("block", "POST", f"/volumes/{vol}/detach")
                wait(lambda: volume()["status"] in ("available", "error"), TIMEOUT["step"], "the volume to be detached")
                api.call("block", "POST", f"/volumes/{vol}/extend", {"new_size": size})
                wait(lambda: volume()["status"] in ("available", "error"), TIMEOUT["step"], "the volume to grow")
                if volume()["size_gb"] < size:
                    raise Failure("the volume did not grow: extend")
            if size:
                _upd(sf, Inst, iid, size_gb=size)
            if flavor:
                api.call("compute", "POST", f"/servers/{srv}/resize", {"flavor": flavor})
                wait(lambda: server("VERIFY_RESIZE"), TIMEOUT["vm"], "the server to change")
                api.call("compute", "POST", f"/servers/{srv}/confirmResize")
                _upd(sf, Inst, iid, flavor=flavor)
        except Exception as exc:  # best-effort: it is put back below, and the reason is shown
            log.error("database %s: %s", iid, exc)
            error = str(exc)[:250]
        try:
            as_it_was()
            _upd(sf, Inst, iid, status=was, error=error, agent_seen_at=None)
        except Exception as exc:  # best-effort: the row says so; the same can be asked again
            error = f"{AGAIN}{error or exc}"[:300]
            _upd(sf, Inst, iid, status="error", error=error)
        if error:
            publish_event("database.error", {**about_it, "reason": error})
        else:
            publish_event("database.update", {**about_it, "change": "size", **({"flavor": flavor} if flavor else {}), **({"size_gb": size} if size else {})})

def _gone(api, svc, path):
    def check():
        d = api.call(svc, "GET", path, ok=(200, 404))
        return d is None or d.get("status") == "DELETED"  # compute keeps a DELETED record
    return check

def teardown(sf, Inst, iid: str, api) -> None:
    try:
        me = wait(lambda: _claim(sf, Inst, iid, ("deleting", "error")), TIMEOUT["step"], "the work on it to stop")
        with _working(sf, Inst, iid, me):
            _upd(sf, Inst, iid, status="deleting", error=None)
            clear(sf, Inst, iid, api)
            _forget(sf, Inst, iid)
    except Exception as exc:  # best-effort: keep the row (status error) so delete can be retried
        _fail(sf, Inst, iid, exc)

def clear(sf, Inst, iid, api):
    """Delete all that an instance is made of, but its row."""
    from . import replicas
    replicas.dissolve(sf, Inst, iid, api)
    replicas.forget_copy(sf, Inst, iid, api)
    with sf() as db:
        row = db.get(Inst, iid)
        r = {k: getattr(row, k) for k in ("server_id", "container_id", "volume_id", "share_id", "share_net_id", "rule_id", "sg_id")}
    gone = (200, 202, 204, 404)
    if r["server_id"]:
        api.call("compute", "DELETE", f"/servers/{r['server_id']}", ok=gone)
        wait(_gone(api, "compute", f"/servers/{r['server_id']}"), TIMEOUT["step"], "the server to be deleted")
        _upd(sf, Inst, iid, server_id=None)
    if r["container_id"]:
        api.call("container", "DELETE", f"/containers/{r['container_id']}", ok=gone)
        wait(_gone(api, "container", f"/containers/{r['container_id']}"), TIMEOUT["step"], "the container to be deleted")
        _upd(sf, Inst, iid, container_id=None)
    if r["volume_id"]:
        api.call("block", "POST", f"/volumes/{r['volume_id']}/detach", ok=gone + (409,))
        api.call("block", "DELETE", f"/volumes/{r['volume_id']}", ok=gone)
        _upd(sf, Inst, iid, volume_id=None)
    if r["rule_id"] and r["share_id"]:
        api.call("file", "DELETE", f"/shares/{r['share_id']}/access/{r['rule_id']}", ok=gone)
        _upd(sf, Inst, iid, rule_id=None)
    if r["share_id"]:
        api.call("file", "DELETE", f"/shares/{r['share_id']}", ok=gone)
        wait(_gone(api, "file", f"/shares/{r['share_id']}"), TIMEOUT["step"], "the share to be deleted")
        _upd(sf, Inst, iid, share_id=None)
    if r["share_net_id"]:
        api.call("file", "DELETE", f"/share-networks/{r['share_net_id']}", ok=gone)
        wait(_gone(api, "file", f"/share-networks/{r['share_net_id']}"), TIMEOUT["step"], "the share network to be deleted")
        _upd(sf, Inst, iid, share_net_id=None)
    if r["sg_id"]:
        def del_sg():  # the port may still be going away
            try:
                api.call("net", "DELETE", f"/security-groups/{r['sg_id']}", ok=gone)
                return True
            except Failure:
                return False
        wait(del_sg, TIMEOUT["step"], "the security group to be deletable")
        _upd(sf, Inst, iid, sg_id=None, rules=None)

def _forget(sf, Inst, iid):
    with sf() as db:
        db.execute(text("DELETE FROM db_tasks WHERE instance_id = :i"), {"i": iid})
        row = db.get(Inst, iid)
        gone = event(row)
        db.delete(row)
        db.commit()
    publish_event("database.delete", gone)
