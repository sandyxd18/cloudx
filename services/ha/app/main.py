from __future__ import annotations
import os
from shared.config import load_service_config
load_service_config("ha-api")

"""cloudx ha API (Masakari-like): heartbeat host monitor, iSCSI fencing, evacuate of protected servers."""

import logging
import threading
import time
from datetime import datetime
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from shared import policy
from shared.auth_middleware import InternalAuth
from shared.cors import cors_origins
from shared.domain import can_see, owns, visible_projects
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema

from . import monitor, recovery
from .models import Base, Host, Notification, Protected, Recovery  # noqa: F401  (Base: the tests)

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg://cloudx:cloudx@127.0.0.1:5432/cloudx")
log = logging.getLogger("ha-api")

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine)

app = FastAPI(title="cloudx ha-api", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=cors_origins(), allow_methods=["*"], allow_headers=["*"])
if RequestIDMiddleware:
    app.add_middleware(RequestIDMiddleware)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

DB = Annotated[Session, Depends(get_db)]
Caller = lambda action: Annotated[dict, Depends(policy.require(action))]   # noqa: E731

def make_api():  # tests replace this with a fake
    return monitor.Api()

LOCK_KEY = 80200001  # pg advisory lock: whoever holds it runs the monitor
_lock_conn = None

def is_leader() -> bool:
    """True while this process holds the monitor lock; takes it over when free.

    Session-level lock on a dedicated connection, so it vanishes with the process or connection: no lease to renew.
    ponytail: SQLite (tests, single instance) is always leader; a half-open PG connection frees the lock only after the server notices.
    """
    global _lock_conn
    if engine.dialect.name != "postgresql":
        return True
    if _lock_conn is not None:
        try:
            _lock_conn.execute(text("SELECT 1"))
            return True
        except Exception:  # best-effort: a dead lock connection means the lock is gone; fall through to retake it
            log.warning("ha leader lock lost")
            _lock_conn.close()
            _lock_conn = None
    conn = engine.connect()
    if not conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}).scalar():
        conn.close()
        return False
    _lock_conn = conn
    log.warning("ha leader lock taken: this instance now runs the monitor")
    with SessionLocal() as db:
        fresh_start(db)
    return True

def fresh_start(db) -> None:
    """Hosts were judged by the previous leader: each gets a fresh 60 s. Not one that is known to be down, which would
    look as if it had been heard."""
    for h in db.scalars(select(Host).where(Host.state.in_(("up", "suspect")))):
        h.last_seen = datetime.utcnow()
    db.commit()

def start_monitor():  # tests replace this with a no-op
    def loop():
        busy = False
        while True:
            time.sleep(monitor.BUSY if busy else monitor.POLL)
            busy = False
            try:
                if not is_leader():
                    continue
                with SessionLocal() as db:
                    busy = monitor.cycle(db, make_api(), datetime.utcnow(), is_leader)
            except Exception:  # best-effort: one bad cycle must not kill the monitor thread
                log.exception("ha monitor cycle failed")
    threading.Thread(target=loop, daemon=True).start()

@app.on_event("startup")
def startup():
    require_schema(engine, "ha")
    start_monitor()

@app.get("/health")
def health():
    return {"status": "ok"}

def _pid(current: dict) -> str:
    return current.get("project_id") or current.get("tenant_id") or ""   # "" for a domain token: no fixed project

def _iso(d):
    return d.isoformat() if d else None

@app.post("/internal/heartbeat/{host}", dependencies=[InternalAuth])
def heartbeat(host: str, body: dict, db: DB):
    iqn = body.get("initiator_iqn")
    h = db.get(Host, host)
    if not h:
        h = Host(host=host, last_seen=datetime.utcnow(), state="up", fails=0)
        db.add(h)
    h.last_seen = datetime.utcnow()
    if iqn:
        h.initiator_iqn = iqn
    if body.get("address"):
        h.address = body["address"]
    db.commit()
    return {"ok": True}

@app.get("/internal/protected-domains/{host}", dependencies=[InternalAuth])
def protected_domains(host: str, db: DB):
    prot = set(db.scalars(select(Protected.server_id)))
    return {"domains": [s["libvirt_domain_name"] for s in make_api().servers()
                        if s["host"] == host and s["id"] in prot and s["status"] != "DELETED" and s.get("libvirt_domain_name")]}

@app.get("/internal/hosts/{host}", dependencies=[InternalAuth])
def internal_host(host: str, db: DB):
    h = db.get(Host, host)
    if not h:
        raise HTTPException(404, "Host not found")
    return {"state": h.state}

@app.post("/internal/watchdog/{host}", dependencies=[InternalAuth])
def watchdog_seen(host: str, db: DB):
    h = db.get(Host, host)
    if not h:
        raise HTTPException(404, "Host not found")
    h.watchdog_at = datetime.utcnow()
    db.commit()
    return {"ok": True}

@app.get("/hosts")
def list_hosts(current: Caller("ha:host:list"), db: DB):
    return {"items": [{"host": h.host, "state": h.state, "last_seen": _iso(h.last_seen), "fails": h.fails,
                       "has_iqn": bool(h.initiator_iqn), "address": h.address} for h in db.scalars(select(Host).order_by(Host.host))]}

@app.post("/hosts/{host}/reset")
def reset_host(host: str, _: Caller("ha:host:reset"), db: DB):
    """Return a host to service: its block at the NFS server is lifted, and it takes servers again."""
    h = db.get(Host, host)
    if not h:
        raise HTTPException(404, "Host not found")
    if h.state == "recovering":
        raise HTTPException(409, "the recovery of this host is under way; see GET /notifications")
    api = make_api()
    if h.address:  # the node may be blocked at the NFS server; only when that is undone is it safe to call it up again
        try:
            api.unfence(h.address)
        except Exception as exc:
            raise HTTPException(502, f"could not unfence {h.address} at the NFS server: {exc}"[:300])
    try:
        api.force_up(h.host)
    except Exception as exc:
        raise HTTPException(502, f"compute-api did not take the host back: {exc}"[:300])
    h.state, h.fails, h.suspect_at, h.last_seen, h.nfs_blocked = "up", 0, None, datetime.utcnow(), False
    db.commit()
    return {"host": h.host, "state": h.state}

def _prot(p: Protected) -> dict:
    return {"server_id": p.server_id, "project_id": p.project_id, "created_at": _iso(p.created_at)}

@app.get("/protected")
def list_protected(current: Caller("ha:protected:list"), db: DB):
    q = select(Protected).order_by(Protected.created_at)
    ids = visible_projects(current)
    if ids is not None:
        q = q.where(Protected.project_id.in_(ids or [_pid(current)]))
    return {"items": [_prot(p) for p in db.scalars(q)]}

@app.put("/protected/{server_id}")
def protect(server_id: str, current: Caller("ha:protected:create"), db: DB):
    api = make_api()
    try:
        srv = api.server(server_id)
        server_id = srv.get("id") or server_id  # the CLI may send a name; volumes and rows are keyed by the id
        vols = api.server_volume_hosts(server_id)
    except monitor.Failure:
        raise HTTPException(404, "Server not found") from None
    if not can_see(current, srv.get("project_id")):
        raise HTTPException(404, "Server not found")
    if not owns(current, srv.get("project_id")):
        raise HTTPException(403, "Not allowed")
    if not vols or None in vols:
        raise HTTPException(422, "server volumes could not be located; only servers with a known root volume can be protected")
    if srv.get("host") in vols:
        raise HTTPException(422, "a volume lives on the same host as the server; it would be lost with that host")
    p = db.get(Protected, server_id)
    if not p:
        p = Protected(server_id=server_id, project_id=srv["project_id"])
        db.add(p)
        db.commit()
    return _prot(p)

@app.delete("/protected/{server_id}", status_code=204)
def unprotect(server_id: str, current: Caller("ha:protected:delete"), db: DB):
    p = db.get(Protected, server_id)
    if not p:  # a name: resolve it to the id the row is keyed by
        try:
            p = db.get(Protected, make_api().server(server_id).get("id"))
        except monitor.Failure:  # best-effort: the server may already be gone; then only an id can match
            p = None
    if not p or not can_see(current, p.project_id):
        raise HTTPException(404, "Server is not protected")
    if not owns(current, p.project_id):
        raise HTTPException(403, "Not allowed")
    db.delete(p)
    db.commit()

@app.get("/recoveries")
def list_recoveries(current: Caller("ha:recovery:list"), db: DB):
    q = select(Recovery).order_by(Recovery.started_at.desc()).limit(200)
    ids = visible_projects(current)
    if ids is not None:
        q = q.where(Recovery.project_id.in_(ids or [_pid(current)]))
    return {"items": [_rec(r) for r in db.scalars(q)]}

def _rec(r: Recovery) -> dict:
    return {"id": r.id, "notification_id": r.notification_id, "host": r.host, "server_id": r.server_id, "status": r.status, "message": r.message,
            "attempts": r.attempts, "next_at": _iso(r.next_at) if r.status == "pending" else None,
            "started_at": _iso(r.started_at), "finished_at": _iso(r.finished_at)}

@app.post("/recoveries/{recovery_id}/retry", status_code=202)
def retry_recovery(recovery_id: str, _: Caller("ha:recovery:retry"), db: DB):
    """Try a server once more whose recovery had failed."""
    r = db.get(Recovery, recovery_id)
    if not r:
        raise HTTPException(404, "Recovery not found")
    h = db.get(Host, r.host)
    if r.status != "failed" or not r.notification_id or not r.server_id:
        raise HTTPException(409, f"only a server whose recovery failed can be tried again (this one is {r.status})")
    if not h or h.state not in ("fenced", "down", "recovering"):
        raise HTTPException(409, "the host is in service again; the server is not moved off it")
    newer = select(Recovery.id).where(Recovery.server_id == r.server_id, Recovery.id != r.id, Recovery.started_at > r.started_at)
    if db.scalar(newer.limit(1)):
        raise HTTPException(409, "there is a newer recovery of this server")
    recovery.again(db, r, datetime.utcnow())
    return _rec(r)

class NotificationIn(BaseModel):
    host: str = Field(max_length=255)
    source: str = Field("admin", min_length=1, max_length=200)
    payload: str | None = Field(None, max_length=2000)

def _note(n: Notification) -> dict:
    return {"id": n.id, "host": n.host, "source": n.source, "payload": n.payload, "status": n.status, "message": n.message,
            "created_at": _iso(n.created_at), "finished_at": _iso(n.finished_at)}

@app.get("/notifications")
def list_notifications(_: Caller("ha:notification:list"), db: DB):
    return {"items": [_note(n) for n in db.scalars(select(Notification).order_by(Notification.created_at.desc()).limit(200))]}

@app.post("/notifications", status_code=202)
def create_notification(body: NotificationIn, _: Caller("ha:notification:create"), db: DB):
    """Say that a host is down, so that its recovery starts without the 90 seconds of silence. A host that is still heard keeps its servers."""
    h = db.get(Host, body.host, with_for_update=True)
    if not h:
        raise HTTPException(404, "Host not found")
    return _note(recovery.report(db, h, body.source, datetime.utcnow(), body.payload))
