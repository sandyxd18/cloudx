from __future__ import annotations
import os
from shared.config import load_service_config
load_service_config("database-api")

"""cloudx database API (Trove/RDS-like): PostgreSQL and MariaDB on a VM or in a container, built from the other CloudX APIs."""

import hashlib
import logging
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal

import requests
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from shared.db import make_engine
from sqlalchemy import JSON, Boolean, DateTime, Integer, String, UniqueConstraint, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker, object_session

from shared import policy
from shared.auth_middleware import InternalAuth
from shared.catalog_http import install_catalog_error_handler
from shared.cors import cors_origins
from shared.db_cloudinit import PORTS, verifier
from shared.db_validate import check_backend_storage, check_cidr, check_engine, check_name, check_object, check_password, check_size, gen_password
from shared.domain import can_see, check_domain_caps, lock_domain, owns, visible_projects
from shared.db_settings import SETTINGS, check_settings, for_engine, from_engine
from shared.internal import internal_headers, token_matches
from shared.samples import Samples
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema

from . import provision, replicas
from .provision import event, publish_event

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg://cloudx:cloudx@127.0.0.1:5432/cloudx")
AUTH_API_URL = os.getenv("AUTH_API_URL", "http://127.0.0.1:8005").rstrip("/")
PUBLIC_URL = os.getenv("DATABASE_PUBLIC_URL", "http://127.0.0.1:8019").rstrip("/")
ADMIN_USER = {"postgresql": "postgres", "mariadb": "root"}
log = logging.getLogger("database-api")
here = sys.modules[__name__]
AGENT = (Path(__file__).parent / "agent.py").read_bytes()   # the program that runs on the server of every instance
AGENT_VERSION = hashlib.sha256(AGENT).hexdigest()
SILENT = timedelta(seconds=60)   # an agent that says nothing for so long: how its database is, is not known
MEASURE = 30                     # seconds between two samples for telemetry-api
samples = Samples()
WAITING = 100                    # tasks of one instance
LATE = timedelta(minutes=5)      # without logs until that is noted, and as long again until there is an event about it

engine = make_engine(DATABASE_URL)
SessionLocal = sessionmaker(bind=engine)

class Base(DeclarativeBase):
    pass

def new_id() -> str:
    return str(uuid.uuid4())

class Instance(Base):
    __tablename__ = "db_instances"
    __table_args__ = (UniqueConstraint("project_id", "name"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String)
    project_id: Mapped[str] = mapped_column(String, index=True)
    engine: Mapped[str] = mapped_column(String)
    backend: Mapped[str] = mapped_column(String)
    storage: Mapped[str] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, default="building")  # building | active | stopped | updating | error | deleting
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    network_id: Mapped[str] = mapped_column(String)
    size_gb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    image: Mapped[str | None] = mapped_column(String, nullable=True)
    flavor: Mapped[str | None] = mapped_column(String, nullable=True)
    allowed_cidr: Mapped[str | None] = mapped_column(String, nullable=True)
    ip: Mapped[str | None] = mapped_column(String, nullable=True)
    sg_id: Mapped[str | None] = mapped_column(String, nullable=True)
    server_id: Mapped[str | None] = mapped_column(String, nullable=True)
    container_id: Mapped[str | None] = mapped_column(String, nullable=True)
    volume_id: Mapped[str | None] = mapped_column(String, nullable=True)
    share_id: Mapped[str | None] = mapped_column(String, nullable=True)
    share_net_id: Mapped[str | None] = mapped_column(String, nullable=True)
    rule_id: Mapped[str | None] = mapped_column(String, nullable=True)
    token_hash: Mapped[str | None] = mapped_column(String, nullable=True)
    ready_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # first time it was usable; the reaper never deletes these
    backup_every_hours: Mapped[int | None] = mapped_column(Integer, nullable=True)  # scheduled backups, run by the reaper
    backup_keep: Mapped[int | None] = mapped_column(Integer, nullable=True)
    worker: Mapped[str | None] = mapped_column(String, nullable=True)       # the thread that works on it, of any database-api
    beat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=datetime.utcnow)  # when that was last heard
    agent_hash: Mapped[str | None] = mapped_column(String, nullable=True)    # empty: a container, or made before there was an agent
    agent_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    agent_error: Mapped[str | None] = mapped_column(String, nullable=True)   # why the database does not answer its agent
    seen: Mapped[dict | None] = mapped_column(JSON, nullable=True)           # version, users, databases, disk, as the agent saw them last
    settings: Mapped[dict | None] = mapped_column(JSON, nullable=True)       # of the engine, as they were asked for
    log_series: Mapped[str | None] = mapped_column(String, nullable=True)    # where its logs go now; empty: they are not kept
    keep_days: Mapped[int | None] = mapped_column(Integer, nullable=True)    # how far back a point in time has to be possible
    recover: Mapped[dict | None] = mapped_column(JSON, nullable=True)        # made from a backup and logs: which, and until when
    primary_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)   # a replica: of which instance
    member: Mapped[dict | None] = mapped_column(JSON, nullable=True)         # what its agent said last of its part in the group
    synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)   # up to when a replica has every change
    turn: Mapped[dict | None] = mapped_column(JSON, nullable=True)           # of a primary: another one is taking over, see replicas.py
    fenced: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")   # was replaced while it did not answer: never a primary again
    balancer: Mapped[dict | None] = mapped_column(JSON, nullable=True)       # of a primary: the address of the group, and who is behind it
    rules: Mapped[dict | None] = mapped_column(JSON, nullable=True)          # of its security group, for the others of the group: address -> rule
    tended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)   # since when a thread sets up the network of the group
    copy_id: Mapped[str | None] = mapped_column(String, nullable=True)       # the volume backup that a replica is made from; gone after that
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

class Task(Base):
    """What the agent has to do. It goes when it is done: the agent then sees the result itself. One that failed stays to be shown."""
    __tablename__ = "db_tasks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)   # their order
    instance_id: Mapped[str] = mapped_column(String, index=True)
    kind: Mapped[str] = mapped_column(String)
    target: Mapped[str] = mapped_column(String)   # user/<name>, database/<name>, admin/
    args: Mapped[dict] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

class Backup(Base):
    __tablename__ = "db_backups"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    instance_id: Mapped[str | None] = mapped_column(String, nullable=True)  # no FK: the backup outlives the instance
    project_id: Mapped[str] = mapped_column(String, index=True)
    name: Mapped[str] = mapped_column(String)
    engine: Mapped[str] = mapped_column(String)
    size_gb: Mapped[int] = mapped_column(Integer)
    volume_backup_id: Mapped[str | None] = mapped_column(String, nullable=True)
    status: Mapped[str] = mapped_column(String, default="creating")  # creating | available | error
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    scheduled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")  # only these are deleted by retention
    log_series: Mapped[str | None] = mapped_column(String, nullable=True)    # the logs that go on from it: those of the series
    log_after: Mapped[int | None] = mapped_column(Integer, nullable=True)    # with a higher id than this
    from_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # by the clock of the server: all that is in it was written before
    worker: Mapped[str | None] = mapped_column(String, nullable=True)       # the thread that works on it, of any database-api
    beat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=datetime.utcnow)  # when that was last heard
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

class LogSeries(Base):
    """Logs of an instance without one missing between them. When one is, or was thrown away, another series begins, which needs a backup of
    its own. It outlives the instance for as long as there is a backup to begin from."""
    __tablename__ = "db_log_series"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    instance_id: Mapped[str] = mapped_column(String, index=True)
    project_id: Mapped[str] = mapped_column(String)
    bucket_id: Mapped[str] = mapped_column(String)
    until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # by the clock of the server: every change before it is in the logs
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    late_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # when it was first seen that nothing came
    told: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")   # there was an event about it
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, server_default=func.now())

class Log(Base):
    __tablename__ = "db_logs"
    __table_args__ = (UniqueConstraint("series_id", "name"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)   # their order
    series_id: Mapped[str] = mapped_column(String, index=True)
    name: Mapped[str] = mapped_column(String)
    mark: Mapped[str] = mapped_column(String)                                # of what is in it
    cut_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)   # every change before it is in the logs that have this time, or an earlier one; empty: it did not arrive yet

app = FastAPI(title="cloudx database-api", version="1.0.0")
install_catalog_error_handler(app)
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
Caller = lambda action: Annotated[dict, Depends(policy.require(f"database:{action}"))]   # noqa: E731

def _check_quota(db: Session, project_id: str) -> None:
    """413 when the project, or its domain, has all its instances. Nobody else gets one in the project until the commit."""
    try:
        r = requests.get(f"{AUTH_API_URL}/internal/projects/{project_id}/quota", headers=internal_headers(), timeout=5)
        r.raise_for_status()
        limits = r.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("quota check skipped (auth-api): %s", exc)   # fails open like the other services
        return

    def used(ids: list[str]) -> int:
        return db.scalar(select(func.count()).select_from(Instance).where(Instance.project_id.in_(ids)))
    lock_domain(db, f"database:{project_id}")
    check_domain_caps(db, limits.get("domain"), {"max_databases": (used, 1)})
    if (cap := limits.get("max_databases")) is not None and used([project_id]) >= cap:
        raise HTTPException(413, f"Quota exceeded: max_databases is {cap}")

def run_async(fn, *args):  # tests replace this to run inline
    threading.Thread(target=fn, args=args, daemon=True).start()

def make_api(headers: dict):  # tests replace this with a fake
    return provision.Api(headers)

@app.on_event("startup")
def startup():
    require_schema(engine, "database")
    sweep()
    threading.Thread(target=_sweeps, daemon=True).start()

def sweep() -> None:
    """Rows whose thread went with its database-api, here or on another controller. Work that is still heard is left alone."""
    def silent(model):
        return or_(model.beat_at.is_(None), model.beat_at < datetime.utcnow() - provision.LOST)
    with SessionLocal() as db:
        db.execute(update(Instance).where(Instance.status.in_(("building", "deleting")), silent(Instance)).values(
            status="error", error="interrupted: database-api was restarted, or had no database for long; delete it, and create it again if you need it"))
        db.execute(update(Instance).where(Instance.status == "updating", silent(Instance)).values(
            status="error", error=provision.AGAIN + "database-api restarted"))
        db.execute(update(Backup).where(Backup.status == "creating", Backup.volume_backup_id.is_(None), silent(Backup)).values(
            status="error", error="interrupted: database-api was restarted, or had no database for long"))
        db.commit()
        follow = [bid for bid in db.scalars(select(Backup.id).where(Backup.status == "creating", silent(Backup)))]
    for bid in follow:   # block-store makes the copy; only the one that waited for it is gone
        run_async(provision.backup_watch, SessionLocal, Backup, bid, make_api(internal_headers()))

# What the state of the server or container says about the database in it; any other state (it starts, moves, is paused) says nothing.
FOLLOW = {"ACTIVE": "active", "SHUTOFF": "stopped", "ERROR": "error", None: "error", "running": "active", "stopped": "stopped", "error": "error"}

def watch() -> None:
    """Databases whose server or container stopped, failed or went without database-api being asked, and those that are back."""
    api = make_api(internal_headers())
    for svc, path, key, ref, what in (("compute", "/internal/servers", "servers", Instance.server_id, "its server"),
                                      ("container", "/internal/containers", "items", Instance.container_id, "its container")):
        with SessionLocal() as db:
            mine = db.execute(select(Instance.id, Instance.status, Instance.error, ref).where(ref.is_not(None), Instance.ready_at.is_not(None), or_(
                Instance.status.in_(("active", "stopped")), (Instance.status == "error") & Instance.error.startswith(what)))).all()
        if not mine:
            continue
        try:
            states = {x["id"]: x["status"] for x in api.call(svc, "GET", path)[key]}
        except Exception as exc:  # best-effort: nobody knows how they are; asked again in 30 seconds
            log.warning("could not see how the databases are: %s", exc)
            continue
        failed = []
        with SessionLocal() as db:
            for iid, was, error, rid in mine:
                state = states.get(rid)
                if state not in FOLLOW:
                    continue
                status = FOLLOW[state]
                why = None if status != "error" else f"{what} was deleted" if state is None else f"{what} is in {state}"
                if (status, why) != (was, error):   # and nobody changed it in the meantime
                    new = {"status": status, "error": why, **({"agent_seen_at": None} if status != was else {})}   # what the agent said before does not count
                    if db.execute(update(Instance).where(Instance.id == iid, Instance.status == was).values(**new)).rowcount and why and was != "error":
                        failed.append(event(db.get(Instance, iid), reason=why))
            db.commit()
        for payload in failed:
            publish_event("database.error", payload)

def tend_groups() -> None:
    replicas.tend_groups(here)

def _sweeps() -> None:
    while True:
        time.sleep(30)
        for work in (sweep, watch, tend_groups, samples.flush, late_logs, clean_logs):
            try:
                work()
            except Exception as exc:  # the database is away for a moment
                log.warning("%s failed: %s", work.__name__, exc)

@app.get("/health")
def health():
    return {"status": "ok"}

def _pid(current: dict) -> str:
    return current.get("project_id") or current.get("tenant_id") or ""   # "" for a domain token: no fixed project

def _health(i: Instance) -> str | None:
    """What the agent says of the database itself; None without an agent, or when the server is not meant to run."""
    if not i.agent_hash or i.status != "active":
        return None
    if not i.agent_seen_at or i.agent_seen_at < datetime.utcnow() - SILENT:
        return "unknown"
    return "down" if i.agent_error else "up"

def _restarts(db: Session, *ids: str) -> dict[str, str | None]:
    """The restarts of the database that were asked for: what went wrong, or None while it has to be done."""
    return dict(db.execute(select(Task.instance_id, Task.error).where(Task.instance_id.in_(ids), Task.kind == "restart").order_by(Task.id)).all())

def _utc(t: datetime | None) -> str | None:
    return t and t.isoformat() + "Z"

def _ranges(db: Session, *series: str) -> dict[str, dict]:
    """From when until when each series can be used: from its oldest backup on."""
    found = db.execute(select(LogSeries, func.min(Backup.from_at)).join(Backup, Backup.log_series == LogSeries.id).where(
        LogSeries.id.in_(series), Backup.status == "available", Backup.from_at <= LogSeries.until).group_by(LogSeries.id)).all()
    return {s.id: {"from": _utc(at), "until": _utc(s.until)} for s, at in found}

def _pitr(db: Session, rows: list[Instance]) -> dict[str, dict]:
    on = {i.log_series: i for i in rows if i.log_series}
    if not on:
        return {}
    ranges = _ranges(db, *on)
    return {on[s.id].id: {"keep_days": on[s.id].keep_days, "from": None, "until": _utc(s.until), "error": s.error, **ranges.get(s.id, {})}
            for s in db.scalars(select(LogSeries).where(LogSeries.id.in_(on)))}

def _group(i: Instance, heads: dict[str, Instance]) -> dict:
    """Its part in a group. The address of a primary with replicas stays the same whoever is the primary."""
    b, said = i.balancer or {}, i.member or {}
    head = heads.get(i.primary_id) if i.primary_id else i
    d = {"role": "replica" if i.primary_id else "primary" if b or i.id in heads else None, "primary_id": i.primary_id, "own_host": i.ip,
         "read_port": None, "replication": None, "lag": None, "replication_error": None, "address_error": b.get("error")}
    if b.get("lb") and set(b.get("members", ())) == {"write", "read"}:
        d.update(host=b["vip"], read_port=PORTS[i.engine] + 1)
    if i.primary_id and head:
        d["replication"] = replicas.state(i, head)
        d.update(lag=said.get("lag") if d["replication"] in ("ok", "promoting") else None, replication_error=said.get("error"))
    return d

def _heads(db: Session, rows: list[Instance]) -> dict[str, Instance]:
    """The primaries that have replicas, of all that these instances have to do with."""
    ids = {i.primary_id or i.id for i in rows}
    return {x.id: x for x in db.scalars(select(Instance).where(Instance.id.in_(ids), Instance.id.in_(select(Instance.primary_id).where(Instance.primary_id.is_not(None)))))}

def _out(i: Instance, password: str | None = None, restarts: dict | None = None, pitr: dict | None = None, heads: dict | None = None) -> dict:
    seen, health = i.seen or {}, _health(i)
    pitr = _pitr(object_session(i), [i]) if pitr is None else pitr
    restarts = _restarts(object_session(i), i.id) if restarts is None else restarts
    if health and i.id in restarts and not restarts[i.id]:
        health = "restarting"
    d = {"id": i.id, "name": i.name, "project_id": i.project_id, "engine": i.engine, "backend": i.backend,
         "storage": i.storage, "status": i.status, "error": i.error, "network_id": i.network_id, "size_gb": i.size_gb, "flavor": i.flavor,
         "host": i.ip, "port": PORTS[i.engine], "admin_user": ADMIN_USER[i.engine], "allowed_cidr": i.allowed_cidr,
         "health": health, "health_error": i.agent_error if health == "down" else None, "restart_error": restarts.get(i.id), "agent": bool(i.agent_hash),
         **{k: seen.get(k) for k in ("version", "connections", "max_connections", "disk", "restart_needed")},
         "backup_every_hours": i.backup_every_hours, "backup_keep": i.backup_keep, "pitr": pitr.get(i.id),
         **_group(i, _heads(object_session(i), [i]) if heads is None else heads),
         "created_at": i.created_at.isoformat() if i.created_at else None}
    if password:
        d["password"] = password
    return d

def _get(db: Session, ref: str, current: dict, write: bool = False) -> Instance:
    i = db.get(Instance, ref)
    if not i or not can_see(current, i.project_id):
        raise HTTPException(404, "Database instance not found")
    if write and not owns(current, i.project_id):
        raise HTTPException(403, "Not allowed")
    return i

class InstanceIn(BaseModel):
    name: str
    engine: str
    backend: str
    network_id: str
    storage: str = "local"
    size_gb: int | None = None
    image: str | None = None
    flavor: str | None = None
    cpu: float = 0.5
    memory_mb: int = 512
    allowed_cidr: str | None = None
    password: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        return check_name(v)

    @field_validator("engine")
    @classmethod
    def _engine(cls, v):
        return check_engine(v)

    @field_validator("password")
    @classmethod
    def _pw(cls, v):
        return check_password(v) if v is not None else v

    @field_validator("allowed_cidr")
    @classmethod
    def _cidr(cls, v):
        return check_cidr(v) if v is not None else v

    @field_validator("size_gb")
    @classmethod
    def _size(cls, v):
        return check_size(v) if v is not None else v

def _auth_headers(request: Request) -> dict:
    h = {k: request.headers[k] for k in ("Authorization", "X-Auth-Token") if request.headers.get(k)}
    if not h:
        raise HTTPException(401, "Authorization header required")
    return h

@app.post("/instances", status_code=201)
def create_instance(body: InstanceIn, request: Request, current: Caller("instance:create"), db: DB):
    try:
        check_backend_storage(body.backend, body.storage)
        if body.engine == "postgresql" and body.storage == "file":
            raise ValueError("postgresql on file (NFS) storage is not supported; use block or local, or mariadb")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    if body.storage in ("block", "file") and body.size_gb is None:
        raise HTTPException(422, "size_gb is required for block and file storage")
    if body.backend == "vm" and not (body.image and body.flavor):
        raise HTTPException(422, "image and flavor are required for a vm")
    headers = _auth_headers(request)
    password = body.password or gen_password()
    i = Instance(name=body.name, project_id=_pid(current), engine=body.engine, backend=body.backend, storage=body.storage,
                 network_id=body.network_id, size_gb=body.size_gb, image=body.image, flavor=body.flavor,
                 allowed_cidr=body.allowed_cidr)
    _check_quota(db, i.project_id)
    db.add(i)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Database instance name already exists") from None
    publish_event("database.create", event(i, current))
    spec = {**body.model_dump(), "password": password, "public_url": PUBLIC_URL}
    run_async(provision.build, SessionLocal, Instance, i.id, make_api(headers), spec)
    return _out(i, password)

@app.get("/instances")
def list_instances(current: Caller("instance:list"), db: DB):
    ids = visible_projects(current)
    q = select(Instance).order_by(Instance.created_at)
    if ids is not None:
        q = q.where(Instance.project_id.in_(ids or [_pid(current)]))
    rows = db.scalars(q).all()
    restarts, pitr, heads = _restarts(db, *(i.id for i in rows if i.agent_hash)), _pitr(db, rows), _heads(db, rows)
    return {"items": [_out(i, restarts=restarts, pitr=pitr, heads=heads) for i in rows]}

@app.get("/instances/{iid}")
def get_instance(iid: str, current: Caller("instance:show"), db: DB):
    return _out(_get(db, iid, current))

@app.delete("/instances/{iid}", status_code=202)
def delete_instance(iid: str, request: Request, current: Caller("instance:delete"), db: DB):
    i = _get(db, iid, current, write=True)
    if i.status == "deleting":
        raise HTTPException(409, "Database instance is already being deleted")
    db.refresh(i, with_for_update=True)
    if names := [x.name for x in replicas.of(here, db, i)]:
        raise HTTPException(409, f"It has replicas: delete {', '.join(names)} first, or promote one")
    _settled(db, i)
    headers, hid = _auth_headers(request), i.primary_id
    i.status, i.error, i.beat_at = "deleting", None, i.beat_at if i.worker else datetime.utcnow()
    db.commit()
    out = _out(i)
    run_async(_delete, iid, hid, make_api(headers))
    return out

def _delete(iid: str, hid: str | None, api) -> None:
    provision.teardown(SessionLocal, Instance, iid, api)
    if hid:   # nobody else is to come from its address
        replicas.tend(here, hid)

def _settled(db: Session, i: Instance) -> None:
    """Not in the middle of a change of the primary."""
    if (head := replicas.head_of(here, db, i)) and head.turn:
        raise HTTPException(409, "The primary of its group is being changed; try again in a minute")

class ChangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    flavor: str | None = Field(None, min_length=1, max_length=255)
    size_gb: int | None = None

    @field_validator("size_gb")
    @classmethod
    def _size(cls, v):
        return check_size(v) if v is not None else v

@app.patch("/instances/{iid}", status_code=202)
def change_instance(iid: str, body: ChangeIn, request: Request, current: Caller("instance:update"), db: DB):
    """Another flavor, or a larger volume. The database is away while its server stops for it."""
    i = _get(db, iid, current, write=True)
    if i.backend != "vm":
        raise HTTPException(422, "only a vm can be changed: change the limits of the container")
    if not (body.flavor or body.size_gb):
        raise HTTPException(422, "name a flavor, a size_gb, or both")
    again = i.status == "error" and (i.error or "").startswith(provision.AGAIN)
    if body.size_gb and (i.storage != "block" or body.size_gb < i.size_gb or body.size_gb == i.size_gb and not again):
        raise HTTPException(422, f"size_gb must be more than {i.size_gb}, and the storage block")
    _settled(db, i)
    if small := [x.name for x in replicas.of(here, db, i) if body.size_gb and x.size_gb < body.size_gb]:
        raise HTTPException(409, f"Its replicas need as much room as it has: enlarge {', '.join(small)} first")
    headers, was = _auth_headers(request), "active" if again else i.status
    if was not in ("active", "stopped") or not db.execute(update(Instance).where(Instance.id == iid, Instance.status == i.status, Instance.worker.is_(None)).values(
            status="updating", error=None, beat_at=datetime.utcnow())).rowcount:
        raise HTTPException(409, f"Instance is {i.status}; a change needs one that is active or stopped")
    db.commit()
    run_async(provision.change, SessionLocal, Instance, iid, make_api(headers), was, body.flavor, body.size_gb)
    db.refresh(i)
    return _out(i)

def _power(iid: str, action: str, request: Request, current: dict, db: Session) -> dict:
    i = _get(db, iid, current, write=True)
    want = {"start": "stopped", "stop": "active"}[action]
    if i.status != want:
        raise HTTPException(409, f"Instance is {i.status}; {action} needs {want}")
    if i.fenced:
        raise HTTPException(409, "It was replaced as the primary, and has changes that the others do not have: rebuild it, or delete it")
    _settled(db, i)
    api = make_api(_auth_headers(request))
    try:
        if i.backend == "vm":
            api.call("compute", "POST", f"/servers/{i.server_id}/{action}")
        else:
            api.call("container", "POST", f"/containers/{i.container_id}/{action}")
    except provision.Failure as exc:
        raise HTTPException(502, str(exc)) from None
    # not over a delete that came in the meantime
    db.execute(update(Instance).where(Instance.id == iid, Instance.status == want).values(
        status="stopped" if action == "stop" else "active", agent_seen_at=None))   # what the agent said before does not count any more
    db.commit()
    db.refresh(i)
    publish_event("database.update", event(i, current, change=action))
    return _out(i)

@app.post("/instances/{iid}/start")
def start_instance(iid: str, request: Request, current: Caller("instance:start"), db: DB):
    return _power(iid, "start", request, current, db)

@app.post("/instances/{iid}/stop")
def stop_instance(iid: str, request: Request, current: Caller("instance:stop"), db: DB):
    return _power(iid, "stop", request, current, db)

# ── the agent on the server, and through it the users and databases ──

class Join(BaseModel):
    hash: str = Field(pattern=r"^[0-9a-f]{64}$")

@app.post("/internal/db-agent/{iid}/join")
def agent_join(iid: str, body: Join, request: Request, db: DB):
    """The server gives the hash of the token that it made, once, with the token of its user data."""
    i = db.get(Instance, iid, with_for_update=True)
    shown = provision.token_hash(request.headers.get("X-Ready-Token", ""))
    if i and i.status == "building" and token_matches(shown, i.token_hash or ""):
        i.agent_hash, i.token_hash = body.hash, None
    elif not (i and token_matches(body.hash, i.agent_hash or "")):   # it joined already, and did not hear so
        raise HTTPException(403, "Not allowed")
    db.commit()
    return {"ok": True}

def _of_agent(iid: str, request: Request, db: DB) -> Instance:
    i = db.get(Instance, iid)
    if not i or not token_matches(provision.token_hash(request.headers.get("X-Database-Agent", "")), i.agent_hash or ""):
        raise HTTPException(401, "Invalid or missing token")
    return i

Agent = Annotated[Instance, Depends(_of_agent)]

@app.get("/internal/db-agent/{iid}/agent")
def agent_program(i: Agent):
    return Response(AGENT, media_type="text/x-python")

class SeenUser(BaseModel):
    name: str = Field(max_length=128)
    databases: list[Annotated[str, Field(max_length=128)]] = Field(max_length=2000)

class Seen(BaseModel):
    version: str = Field(max_length=64)
    connections: int = Field(ge=0)
    max_connections: int = Field(ge=0)
    restart_needed: bool = False
    settings: dict[Annotated[str, Field(max_length=64)], Annotated[str, Field(pattern=r"^-?\d{1,15}(MB|M)?$")]] | None = Field(None, max_length=50)
    databases: list[Annotated[str, Field(max_length=128)]] = Field(max_length=2000)
    users: list[SeenUser] = Field(max_length=2000)

class Disk(BaseModel):
    size: int = Field(ge=0)
    used: int = Field(ge=0)

class Member(BaseModel):
    """What an agent says of the part of its database in a group."""
    role: Literal["primary", "replica", "frozen"]
    hash: str | None = Field(None, max_length=300)       # of the password with which it reads from a primary
    connected: bool | None = None
    position: str | None = Field(None, max_length=300)   # up to which change it is
    lag: float | None = Field(None, ge=0)
    lost: list[Annotated[str, Field(max_length=64)]] | bool | None = None    # a primary: the replicas that are too far behind; a replica: whether it is
    ready: list[Annotated[str, Field(max_length=64)]] | None = Field(None, max_length=10)   # the replicas for which it keeps what they lack
    turn: str | None = Field(None, max_length=64)
    refused: str | None = Field(None, max_length=300)
    error: str | None = Field(None, max_length=300)

class Report(BaseModel):
    seen: Seen | None                  # null: the database does not answer
    error: str | None = Field(None, max_length=300)
    disk: Disk
    done: dict[int, Annotated[str, Field(max_length=300)] | None] = Field({}, max_length=WAITING)   # id of a task -> what went wrong
    now: float | None = Field(None, ge=0, le=1e11)   # its clock
    member: Member | None = None

def _measure(i: Instance, body: Report) -> None:
    found = {"db_up": 1 if body.seen else 0}
    if body.disk.size:
        found["db_disk_percent"] = round(100 * body.disk.used / body.disk.size, 2)
    if body.seen:
        found["db_connections"] = body.seen.connections
        if body.seen.max_connections:
            found["db_connections_percent"] = round(100 * body.seen.connections / body.seen.max_connections, 2)
    if body.member and body.member.lag is not None:
        found["db_replica_lag"] = body.member.lag
    samples.add("database", i.id, i.project_id, found)

@app.post("/internal/db-agent/{iid}/sync")
def agent_sync(body: Report, i: Agent, db: DB):
    """How the database is, and what there is to do."""
    first = 0
    now, new = datetime.utcnow(), {"agent_seen_at": datetime.utcnow(), "agent_error": None if body.seen else body.error or "it does not answer"}
    if body.seen:
        new["seen"] = {**body.seen.model_dump(), "disk": body.disk.model_dump(), "ahead": round(body.now - time.time(), 1) if body.now else 0}
    if not i.agent_seen_at or int(i.agent_seen_at.timestamp()) // MEASURE != int(now.timestamp()) // MEASURE:
        _measure(i, body)
    db.execute(update(Instance).where(Instance.id == i.id).values(**new), execution_options={"synchronize_session": False})
    if body.member:
        new = replicas.told(i, i.primary_id and db.get(Instance, i.primary_id), body.member.model_dump(exclude_none=True), now)
        db.execute(update(Instance).where(Instance.id == i.id).values(**new), execution_options={"synchronize_session": False})
    if body.seen and (not i.primary_id or body.member and body.member.connected):   # the first time: it is ready
        first = db.execute(update(Instance).where(Instance.id == i.id, Instance.status == "building").values(status="active", ready_at=now), execution_options={"synchronize_session": False}).rowcount
    for tid, error in body.done.items():
        mine = (Task.id == tid, Task.instance_id == i.id)
        db.execute(update(Task).where(*mine).values(error=error) if error else delete(Task).where(*mine))
    if body.seen and body.seen.settings is not None and not any(t.kind == "configure" and not t.error for t in _tasks(db, i.id)):
        real = from_engine(i.engine, body.seen.settings)   # not what was asked for when the engine did not start with it
        db.execute(update(Instance).where(Instance.id == i.id).values(settings=real), execution_options={"synchronize_session": False})
    ready = [event(i, change="active")] if first else []
    db.expire(i)
    if done := replicas.heard(here, db, i):
        ready.append(event(i, change="promote"))
    db.commit()
    for payload in ready:
        publish_event("database.update", payload)
    if done:
        run_async(replicas.tend, here, i.id)
    group, soon = replicas.plan(here, db, i)
    return {"version": AGENT_VERSION, "logs": bool(i.log_series), "group": group, "soon": soon, "tasks": [{"id": t.id, "kind": t.kind, "args": t.args} for t in _tasks(db, i.id) if not t.error]}

class NewReplica(BaseModel):
    hash: str = Field(max_length=300)

@app.post("/internal/db-agent/{iid}/replica")
def agent_replica(body: NewReplica, i: Agent, db: DB):
    """For the server of a new replica, before its database starts: where its primary is. The primary hears the hash of the password."""
    if i.status != "building" or not i.primary_id:
        raise HTTPException(409, "It is no new replica")
    i.member = {"hash": body.hash}
    db.commit()
    return replicas.plan(here, db, i)[0]

class LogReport(BaseModel):
    """One of: logs that can be sent, those that were, and until when all of them were; or why that is not possible."""
    offer: list[tuple[Annotated[str, Field(pattern=r"^([0-9A-F]{24}|binlog\.\d{6,10})$")], Annotated[str, Field(pattern=r"^\w{1,64}$")]]] = Field([], max_length=100)
    sent: list[Annotated[str, Field(max_length=64)]] = Field([], max_length=100)
    until: datetime | None = None
    error: str | None = Field(None, max_length=300)

    @field_validator("until")
    @classmethod
    def _until(cls, v):
        return _naive(v)

def _naive(t: datetime | None) -> datetime | None:
    """Every time in the database is UTC without saying so, and one without a zone is taken for UTC."""
    return t.astimezone(timezone.utc).replace(tzinfo=None) if t and t.tzinfo else t

def _follows(before: str, name: str) -> bool:
    if name.startswith("binlog."):
        return before.startswith("binlog.") and int(name[7:]) == int(before[7:]) + 1
    if before.startswith("binlog.") or before[:8] != name[:8]:
        return False
    number = lambda n: int(n[8:16], 16) * 256 + int(n[16:], 16)   # noqa: E731   segments of 16 MB: 256 for each of the middle part
    return number(name) == number(before) + 1

def _new_series(db: Session, i: Instance, bucket_id: str) -> LogSeries:
    s = LogSeries(instance_id=i.id, project_id=i.project_id, bucket_id=bucket_id)
    db.add(s)
    db.flush()
    i.log_series = s.id
    return s

def _key(series_id: str, name: str) -> str:
    return f"{series_id}/{name}.gz"

def _sign(bucket_id: str, method: str, keys: dict[str, str], seconds: int) -> dict[str, str]:
    """name -> key, to name -> URL."""
    api, urls, all_keys = make_api(internal_headers()), {}, list(keys.values())
    for n in range(0, len(all_keys), 1000):
        signed = api.call("object", "POST", f"/internal/buckets/{bucket_id}/signed-urls", {"keys": all_keys[n:n + 1000], "method": method, "expires_in": seconds}, ok=(200, 404))
        if signed is None:
            raise HTTPException(409, "the bucket of the logs is gone")
        urls.update(signed["urls"])
    return {name: urls[key] for name, key in keys.items()}

@app.post("/internal/db-agent/{iid}/logs")
def agent_logs(body: LogReport, i: Agent, db: DB):
    db.refresh(i, with_for_update=True)
    if not i.log_series:
        raise HTTPException(409, "The logs are not wanted")
    s = db.get(LogSeries, i.log_series, with_for_update=True)
    keys = {}
    if body.offer:
        there = {n: m for n, m in db.execute(select(Log.name, Log.mark).where(Log.series_id == s.id))}
        last = db.scalar(select(Log.name).where(Log.series_id == s.id).order_by(Log.id.desc()).limit(1))
        for name, mark in body.offer:
            if there.get(name) != mark:   # else it was offered before, and the agent did not hear that it is here
                if name in there or (last and not _follows(last, name)):
                    log.warning("database %s: the log %s does not follow %s; a new series begins", i.id, name, last)
                    s, there = _new_series(db, i, s.bucket_id), {}
                db.add(Log(series_id=s.id, name=name, mark=mark))
                db.flush()
                there[name], last = mark, name
            keys[name] = _key(s.id, name)
    if body.sent:
        db.execute(update(Log).where(Log.series_id == s.id, Log.name.in_(body.sent), Log.cut_at.is_(None)).values(cut_at=body.until))
    elif body.until:
        s.until, s.error = max(body.until, s.until or body.until), None
    if body.error:
        s.error = body.error
    bucket_id = s.bucket_id
    db.commit()
    if not keys:
        return {"urls": {}}
    try:
        return {"urls": _sign(bucket_id, "PUT", keys, 3600)}
    except provision.Failure as exc:
        log.warning("database %s: %s", i.id, exc)
        raise HTTPException(502, "the object store does not answer: the logs wait on the server of the database") from None

@app.get("/internal/db-agent/{iid}/recover")
def agent_recover(i: Agent, db: DB):
    """For the server that is made from a backup and the logs after it."""
    if i.status != "building" or not (r := i.recover):
        raise HTTPException(409, "There is nothing to recover")
    until, names, end = datetime.fromisoformat(r["time"]), [], None
    for name, cut_at in db.execute(select(Log.name, Log.cut_at).where(Log.series_id == r["series"], Log.id > r["after"]).order_by(Log.id)):
        if end and cut_at != end:
            break
        names.append(name)
        if cut_at and cut_at >= until:   # and the others of that round
            end = cut_at
    try:
        urls = _sign(db.get(LogSeries, r["series"]).bucket_id, "GET", {n: _key(r["series"], n) for n in names}, 7 * 86400) if names else {}
    except provision.Failure as exc:
        raise HTTPException(502, str(exc)) from None
    return {"time": f"{until:%Y-%m-%d %H:%M:%S}", "logs": urls}

class Failed(BaseModel):
    error: str = Field(max_length=300)

@app.post("/internal/db-agent/{iid}/failed")
def agent_failed(body: Failed, i: Agent, db: DB):
    """The server cannot make the database out of the backup and its logs, or a replica out of the copy."""
    if not (i.recover or i.primary_id) or not db.execute(update(Instance).where(Instance.id == i.id, Instance.status == "building").values(status="error", error=body.error),
                                       execution_options={"synchronize_session": False}).rowcount:
        raise HTTPException(409, "It is not being recovered")
    failed = event(i, reason=body.error)
    db.commit()
    publish_event("database.error", failed)
    return {"ok": True}

def late_logs() -> None:
    """Logs that do not come fill the disk of their database, and a point in time is not possible any more. Not for what is over in minutes."""
    now, late = datetime.utcnow(), []
    with SessionLocal() as db:
        for i, s in db.execute(select(Instance, LogSeries).join(LogSeries, LogSeries.id == Instance.log_series)).all():
            ahead = timedelta(seconds=(i.seen or {}).get("ahead", 0))
            if i.status != "active" or (s.until or s.created_at + ahead) - ahead > now - LATE:
                new = {"late_at": None, "told": False}
            elif not s.late_at:
                new = {"late_at": now}
            elif not s.told and s.late_at < now - LATE:
                new = {"told": True}
            else:
                continue
            if any(getattr(s, k) != v for k, v in new.items()) and db.execute(update(LogSeries).where(LogSeries.id == s.id, LogSeries.told == s.told).values(**new),
                                                                              execution_options={"synchronize_session": False}).rowcount and new.get("told"):
                late.append(event(i, reason=s.error or "no log has come for 10 minutes"))
        db.commit()
    for payload in late:
        publish_event("database.pitr.error", payload)

def clean_logs() -> None:
    """Delete the logs that no backup needs, and what is left of an instance that has neither."""
    with SessionLocal() as db:
        ids = list(db.scalars(select(LogSeries.id)))
    for sid in ids:
        with SessionLocal() as db:
            s = db.get(LogSeries, sid, with_for_update=True)   # a backup that begins now does not see less than what stays
            if not s:
                continue
            used, after = db.execute(select(func.count(), func.min(Backup.log_after)).where(Backup.log_series == sid, Backup.status != "error")).one()
            over = not used and not db.scalar(select(Instance.id).where(Instance.log_series == sid))
            q = select(Log.id, Log.name).where(Log.series_id == sid).order_by(Log.id).limit(1000)
            if used:
                q = q.where(Log.id <= after)
            elif not over:
                q = q.where(Log.cut_at.is_not(None))
            old, bucket_id = db.execute(q).all(), s.bucket_id
            db.commit()
        try:
            api = make_api(internal_headers())
            if old:
                api.call("object", "POST", f"/internal/buckets/{bucket_id}/delete-objects", {"keys": [_key(sid, n) for _, n in old]}, ok=(204, 404))   # 404: the user deleted the bucket
            with SessionLocal() as db:
                db.execute(delete(Log).where(Log.id.in_([n for n, _ in old])))
                last = over and len(old) < 1000
                if last:
                    db.execute(delete(LogSeries).where(LogSeries.id == sid))
                    last = not db.scalar(select(LogSeries.id).where(LogSeries.bucket_id == bucket_id).limit(1))
                db.commit()
            if last:
                api.call("object", "DELETE", f"/internal/buckets/{bucket_id}", ok=(204, 404, 409))   # 409: there is something else in it
        except provision.Failure as exc:
            log.warning("logs of %s were not deleted: %s", sid, exc)

def _tasks(db: Session, iid: str) -> list[Task]:
    return list(db.scalars(select(Task).where(Task.instance_id == iid).order_by(Task.id)))

def _no_replica(i: Instance) -> None:
    if i.primary_id:
        raise HTTPException(409, "This is a replica: it has what its primary has. Do it there")

def _guest(db: Session, iid: str, current: dict, write: bool = False, own: bool = False) -> Instance:
    """`own`: what a replica has of its own, and not from its primary."""
    i = _get(db, iid, current, write)
    if write and not own:
        _no_replica(i)
    if write:
        _settled(db, i)
    if not i.agent_hash and i.status == "building":
        raise HTTPException(409, "Instance is building")
    if not i.agent_hash:
        raise HTTPException(409, "This instance has no agent: only one on a vm that was made by CloudX 2.0 has. A backup of a vm can be restored into a new instance")
    if write and _health(i) != "up":
        raise HTTPException(409, f"The database cannot be changed now: the instance is {i.status}, and the database is {_health(i) or 'not running'}")
    return i

def _ask(db: Session, i: Instance, current: dict, kind: str, target: str, **args) -> None:
    """Something for the agent. What failed for the same user or database before is not of interest any more."""
    db.scalar(select(Instance.id).where(Instance.id == i.id).with_for_update())
    db.execute(delete(Task).where(Task.instance_id == i.id, Task.target == target, Task.error.is_not(None)))
    if db.scalar(select(func.count()).select_from(Task).where(Task.instance_id == i.id, Task.error.is_(None))) >= WAITING:
        raise HTTPException(429, "The agent has enough to do; try again later")
    db.add(Task(instance_id=i.id, kind=kind, target=target, args=args))
    asked = event(i, current, change=kind, **({"target": t} if (t := target.partition("/")[2]) else {}))
    db.commit()
    publish_event("database.update", asked)

DOING = {"create_user": "creating", "create_database": "creating", "delete_user": "deleting", "delete_database": "deleting"}

def _objects(db: Session, i: Instance, kind: Literal["user", "database"]) -> dict[str, dict]:
    """What the agent saw, and over it what it has to do still, or could not do."""
    seen = i.seen or {}
    out = {u["name"]: {**u, "status": "active", "error": None} for u in seen.get("users", [])} if kind == "user" else \
        {d: {"name": d, "status": "active", "error": None} for d in seen.get("databases", [])}
    for t in _tasks(db, i.id):
        what, _, name = t.target.partition("/")
        if what == kind:
            row = out.setdefault(name, {"name": name, **({"databases": t.args.get("databases", [])} if kind == "user" else {})})
            row.update(status="error" if t.error else DOING.get(t.kind, "updating"), error=t.error)
    return out

def _object(db: Session, i: Instance, kind: Literal["user", "database"], name: str) -> dict:
    if not (row := _objects(db, i, kind).get(name)):
        raise HTTPException(404, f"There is no {kind} {name}")
    return row

def _password(given: str | None) -> str:
    return given or gen_password()

class PasswordIn(BaseModel):
    password: str | None = None

    @field_validator("password")
    @classmethod
    def _pw(cls, v):
        return check_password(v) if v is not None else v

class DatabaseIn(BaseModel):
    name: str

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        return check_object(v)

class UserIn(PasswordIn, DatabaseIn):
    databases: list[str] = Field([], max_length=50)

@app.get("/instances/{iid}/databases")
def list_databases(iid: str, current: Caller("database:list"), db: DB):
    return {"items": sorted(_objects(db, _guest(db, iid, current), "database").values(), key=lambda d: d["name"])}

@app.post("/instances/{iid}/databases", status_code=202)
def create_database(iid: str, body: DatabaseIn, current: Caller("database:create"), db: DB):
    i = _guest(db, iid, current, write=True)
    if _objects(db, i, "database").get(body.name, {"status": "error"})["status"] != "error":
        raise HTTPException(409, f"There is a database {body.name} already")
    _ask(db, i, current, "create_database", f"database/{body.name}", database=body.name)
    return _object(db, i, "database", body.name)

@app.delete("/instances/{iid}/databases/{name}", status_code=202)
def delete_database(iid: str, name: str, current: Caller("database:delete"), db: DB):
    i = _guest(db, iid, current, write=True)
    _object(db, i, "database", name)
    _ask(db, i, current, "delete_database", f"database/{_named(name)}", database=name)
    return _object(db, i, "database", name)

@app.get("/instances/{iid}/users")
def list_users(iid: str, current: Caller("user:list"), db: DB):
    return {"items": sorted(_objects(db, _guest(db, iid, current), "user").values(), key=lambda u: u["name"])}

@app.post("/instances/{iid}/users", status_code=202)
def create_user(iid: str, body: UserIn, current: Caller("user:create"), db: DB):
    """The password is in this answer only."""
    i = _guest(db, iid, current, write=True)
    if _objects(db, i, "user").get(body.name, {"status": "error"})["status"] != "error":
        raise HTTPException(409, f"There is a user {body.name} already")
    for d in body.databases:
        _object(db, i, "database", _named(d))
    pw = _password(body.password)
    _ask(db, i, current, "create_user", f"user/{body.name}", user=body.name, password_hash=verifier(i.engine, pw), databases=body.databases)
    return {**_object(db, i, "user", body.name), "password": pw}

@app.delete("/instances/{iid}/users/{name}", status_code=202)
def delete_user(iid: str, name: str, current: Caller("user:delete"), db: DB):
    i = _guest(db, iid, current, write=True)
    _object(db, i, "user", name)
    _ask(db, i, current, "delete_user", f"user/{_named(name)}", user=name)
    return _object(db, i, "user", name)

@app.post("/instances/{iid}/users/{name}/password", status_code=202)
def change_password(iid: str, name: str, body: PasswordIn, current: Caller("user:update"), db: DB):
    i = _guest(db, iid, current, write=True)
    _object(db, i, "user", name)
    pw = _password(body.password)
    _ask(db, i, current, "set_password", f"user/{_named(name)}", user=name, password_hash=verifier(i.engine, pw))
    return {**_object(db, i, "user", name), "password": pw}

def _access(iid: str, name: str, database: str, kind: str, current: dict, db: Session) -> dict:
    i = _guest(db, iid, current, write=True)
    _object(db, i, "user", name)
    _object(db, i, "database", database)
    _ask(db, i, current, kind, f"user/{_named(name)}", user=name, database=_named(database))
    return _object(db, i, "user", name)

@app.put("/instances/{iid}/users/{name}/databases/{database}", status_code=202)
def grant_access(iid: str, name: str, database: str, current: Caller("user:update"), db: DB):
    return _access(iid, name, database, "grant", current, db)

@app.delete("/instances/{iid}/users/{name}/databases/{database}", status_code=202)
def revoke_access(iid: str, name: str, database: str, current: Caller("user:update"), db: DB):
    return _access(iid, name, database, "revoke", current, db)

@app.post("/instances/{iid}/reset-password", status_code=202)
def reset_password(iid: str, body: PasswordIn, current: Caller("instance:reset_password"), db: DB):
    """A new password of the admin, in this answer only."""
    i = _guest(db, iid, current, write=True)
    pw = _password(body.password)
    _ask(db, i, current, "reset_admin", "admin/", password_hash=verifier(i.engine, pw))
    return {"admin_user": ADMIN_USER[i.engine], "password": pw}

def _about_engine(db: Session, i: Instance, kind: str) -> dict:
    """What became of the last `kind` that was asked for."""
    t = next((t for t in _tasks(db, i.id) if t.target == f"{kind}/"), None)
    return {"status": "active" if not t else "error" if t.error else "updating", "error": t.error if t else None}

def _settings(db: Session, i: Instance) -> dict:
    return {"settings": i.settings or {}, "restart_needed": bool((i.seen or {}).get("restart_needed")), **_about_engine(db, i, "settings"),
            "available": [{"name": n, "min": a, "max": z, "unit": u, "description": d} for n, (a, z, u, d) in SETTINGS[i.engine].items()]}

@app.get("/instances/{iid}/settings")
def show_settings(iid: str, current: Caller("setting:show"), db: DB):
    return _settings(db, _guest(db, iid, current))

class SettingsIn(BaseModel):
    settings: dict[str, int | None] = Field(max_length=50)   # null: back to the default

@app.patch("/instances/{iid}/settings", status_code=202)
def change_settings(iid: str, body: SettingsIn, current: Caller("setting:update"), db: DB):
    i = _guest(db, iid, current, write=True, own=True)
    db.refresh(i, with_for_update=True)
    new = {k: v for k, v in {**(i.settings or {}), **body.settings}.items() if v is not None}
    try:
        check_settings(i.engine, {**{k: v for k, v in body.settings.items() if k not in SETTINGS[i.engine]}, **new})   # an unknown name is refused with null too
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    i.settings = new
    db.execute(delete(Task).where(Task.instance_id == iid, Task.kind == "restart", Task.error.is_not(None)))   # it was about the settings of before
    _ask(db, i, current, "configure", "settings/", settings=for_engine(i.engine, new))
    return _settings(db, i)

@app.post("/instances/{iid}/restart", status_code=202)
def restart_instance(iid: str, current: Caller("instance:restart"), db: DB):
    """The database, not its server."""
    i = _guest(db, iid, current, write=True, own=True)
    if iid in (r := _restarts(db, iid)) and not r[iid]:
        raise HTTPException(409, "It is being restarted")
    _ask(db, i, current, "restart", "restart/")
    return _out(i)

def _named(name: str) -> str:
    """Of what SQL made there can be any name; only those that the API could have given are changed here."""
    try:
        return check_object(name)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


# ── backup / restore (VM + block only: a crash-consistent copy of the data volume) ──

def _bout(b: Backup) -> dict:
    return {"id": b.id, "name": b.name, "instance_id": b.instance_id, "engine": b.engine, "size_gb": b.size_gb,
            "status": b.status, "error": b.error, "scheduled": bool(b.scheduled), "pitr": bool(b.log_series),
            "created_at": b.created_at.isoformat() if b.created_at else None}

def _get_backup(db: Session, bid: str, current: dict, write: bool = False) -> Backup:
    b = db.get(Backup, bid)
    if not b or not can_see(current, b.project_id):
        raise HTTPException(404, "Database backup not found")
    if write and not owns(current, b.project_id):
        raise HTTPException(403, "Not allowed")
    return b

def _hold(db: Session, bid: str) -> None:
    """Until this request commits: of a delete and a restore at the same moment, the second sees what the first did."""
    if not db.scalar(select(Backup.id).where(Backup.id == bid).with_for_update()):
        raise HTTPException(404, "Database backup not found")

class BackupIn(BaseModel):
    name: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        return check_name(v) if v else None

class RestoreIn(BaseModel):
    name: str
    network_id: str
    image: str
    flavor: str
    allowed_cidr: str | None = None
    password: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        return check_name(v)

    @field_validator("password")
    @classmethod
    def _pw(cls, v):
        return check_password(v) if v is not None else v

    @field_validator("allowed_cidr")
    @classmethod
    def _cidr(cls, v):
        return check_cidr(v) if v is not None else v

@app.post("/instances/{iid}/backups", status_code=202)
def create_backup(iid: str, body: BackupIn, request: Request, current: Caller("backup:create"), db: DB, scheduled: bool = False):
    i = _get(db, iid, current, write=True)
    if i.backend != "vm" or i.storage != "block":
        raise HTTPException(422, "backups are only supported for a vm with block storage")
    _no_replica(i)
    if i.status != "active" or not i.volume_id:
        raise HTTPException(409, f"Instance is {i.status}; a backup needs an active instance")
    api = make_api(_auth_headers(request))
    b = Backup(instance_id=i.id, project_id=i.project_id,
               name=body.name or f"{i.name}-backup" + (f"-{datetime.utcnow():%Y%m%d%H%M}" if scheduled else ""), engine=i.engine,
               size_gb=i.size_gb or 1, scheduled=scheduled)
    if i.log_series:   # the logs after those that are here now: some may be in the copy too, which does no harm
        db.get(LogSeries, i.log_series, with_for_update=True)
        b.log_series, b.log_after = i.log_series, db.scalar(select(func.max(Log.id)).where(Log.series_id == i.log_series, Log.cut_at.is_not(None))) or 0
    db.add(b)
    db.commit()
    try:
        b.volume_backup_id = api.call("block", "POST", f"/volumes/{i.volume_id}/backup", {"name": b.name})["id"]
    except provision.Failure as exc:
        db.delete(b)
        db.commit()
        raise HTTPException(502, str(exc)) from None
    db.commit()
    publish_event("database.backup.create", event(b, current))
    run_async(provision.backup_watch, SessionLocal, Backup, b.id, api)
    return _bout(b)

class ScheduleIn(BaseModel):
    every_hours: int | None = Field(None, ge=1, le=8760)
    keep: int | None = Field(None, ge=1, le=1000)

    @model_validator(mode="after")
    def _both_or_none(self):
        if (self.every_hours is None) != (self.keep is None):
            raise ValueError("every_hours and keep must be set together (or both null to turn the schedule off)")
        return self

@app.put("/instances/{iid}/backup-schedule")
def set_backup_schedule(iid: str, body: ScheduleIn, current: Caller("backup:schedule"), db: DB):
    i = _get(db, iid, current, write=True)
    if body.every_hours and (i.backend != "vm" or i.storage != "block"):
        raise HTTPException(422, "backups are only supported for a vm with block storage")
    _no_replica(i)
    if i.log_series and not body.every_hours:
        raise HTTPException(409, "A point in time needs backups to begin from: disable pitr first")
    i.backup_every_hours, i.backup_keep = body.every_hours, body.keep
    db.commit()
    return _out(i)

@app.get("/internal/backup-due", dependencies=[InternalAuth])
def backup_due(db: DB):
    """Active instances whose schedule says a backup is due (the reaper creates it)."""
    now = datetime.utcnow()
    out = []
    for i in db.scalars(select(Instance).where(Instance.backup_every_hours.is_not(None), Instance.status == "active")):
        mine = list(db.scalars(select(Backup).where(Backup.instance_id == i.id).order_by(Backup.created_at.desc())))
        last = next((b for b in mine if b.scheduled), None)
        if any(b.status == "creating" for b in mine):
            continue
        first = i.log_series and not any(b.log_series == i.log_series and b.status == "available" for b in mine)   # the logs are of no use before it
        if first:
            due = bool(db.get(LogSeries, i.log_series).until) and (not mine or mine[0].status != "error" or mine[0].created_at < now - timedelta(hours=1))
        else:
            due = last is None or last.created_at < now - timedelta(hours=i.backup_every_hours)
        if due:
            out.append({"id": i.id, "kind": "database"})
    return {"items": out}

@app.get("/internal/backup-expired", dependencies=[InternalAuth])
def backup_expired(db: DB):
    """Scheduled, available backups beyond the instance's `keep` newest, and older than the point in time that has to be possible. Manual and
    failed backups are never listed."""
    out = []
    for i in db.scalars(select(Instance).where(Instance.backup_keep.is_not(None))):
        ok = db.scalars(select(Backup).where(Backup.instance_id == i.id, Backup.scheduled.is_(True), Backup.status == "available")
                        .order_by(Backup.created_at.desc()))
        ok = list(ok)
        keep = i.backup_keep
        if i.log_series and i.keep_days:   # also the newest one that is older than these days: they begin from it
            start = datetime.utcnow() - timedelta(days=i.keep_days)
            keep = max(keep, next((n for n, b in enumerate(ok, 1) if b.created_at <= start), len(ok)))
        out += [{"id": b.id, "kind": "backup"} for b in ok[keep:]]
    return {"items": out}

@app.get("/backups")
def list_backups(current: Caller("backup:list"), db: DB):
    ids = visible_projects(current)
    q = select(Backup).order_by(Backup.created_at)
    if ids is not None:
        q = q.where(Backup.project_id.in_(ids or [_pid(current)]))
    return {"items": [_bout(b) for b in db.scalars(q)]}

@app.get("/backups/{bid}")
def get_backup(bid: str, current: Caller("backup:show"), db: DB):
    return _bout(_get_backup(db, bid, current))

@app.delete("/backups/{bid}", status_code=202)
def delete_backup(bid: str, request: Request, current: Caller("backup:delete"), db: DB):
    b = _get_backup(db, bid, current, write=True)
    _hold(db, bid)
    if db.scalar(select(Instance.id).where(Instance.worker.endswith(provision.reads(bid)), Instance.beat_at > datetime.utcnow() - provision.LOST)):
        raise HTTPException(409, "Backup is being restored")
    if b.volume_backup_id:
        try:
            make_api(_auth_headers(request)).call("block", "DELETE", f"/backups/{b.volume_backup_id}", ok=(200, 202, 204, 404))
        except provision.Failure as exc:
            raise HTTPException(502, str(exc)) from None
    gone = event(b, current)
    db.delete(b)
    db.commit()
    publish_event("database.backup.delete", gone)
    return {"id": bid, "status": "deleting"}

@app.post("/backups/{bid}/restore", status_code=201)
def restore_backup(bid: str, body: RestoreIn, request: Request, current: Caller("backup:restore"), db: DB):
    return _restore(db, _get_backup(db, bid, current, write=True), body, request, current)

def _restore(db: Session, b: Backup, body: RestoreIn, request: Request, current: dict, until: datetime | None = None) -> dict:
    bid = b.id
    _hold(db, bid)
    if b.status != "available" or not b.volume_backup_id:
        raise HTTPException(409, f"Backup is {b.status}; restore needs an available backup")
    headers = _auth_headers(request)
    password = body.password or gen_password()
    i = Instance(name=body.name, project_id=b.project_id, engine=b.engine, backend="vm", storage="block",
                 network_id=body.network_id, size_gb=b.size_gb, image=body.image, flavor=body.flavor,
                 allowed_cidr=body.allowed_cidr, worker=provision.reads(bid),
                 recover={"series": b.log_series, "after": b.log_after, "time": until.isoformat()} if until else None)
    _check_quota(db, i.project_id)
    db.add(i)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Database instance name already exists") from None
    publish_event("database.create", event(i, current, backup_id=bid, **({"time": _utc(until)} if until else {})))
    spec = {"engine": b.engine, "backend": "vm", "storage": "block", "network_id": body.network_id, "size_gb": b.size_gb,
            "image": body.image, "flavor": body.flavor, "allowed_cidr": body.allowed_cidr, "password": password,
            "public_url": PUBLIC_URL, "backup_volume_id": b.volume_backup_id, "backup_id": bid, "restore": True, "recover": bool(until)}
    run_async(provision.build, SessionLocal, Instance, i.id, make_api(headers), spec)
    return _out(i, password)


# ── a point in time: a backup, and the logs that the agent sent to a bucket of the project ──

class PitrIn(BaseModel):
    keep_days: int = Field(7, ge=1, le=35)

@app.put("/instances/{iid}/pitr")
def enable_pitr(iid: str, body: PitrIn, request: Request, current: Caller("pitr:enable"), db: DB):
    """On, or for another number of days. The agent restarts the database once for it."""
    i = _guest(db, iid, current, write=True)
    if i.backend != "vm" or i.storage != "block":
        raise HTTPException(422, "a point in time is only possible for a vm with block storage")
    if _pid(current) != i.project_id:
        raise HTTPException(403, "The logs go to a bucket of the project of the instance: use a token of that project")
    if not i.log_series:
        api, bucket = make_api(_auth_headers(request)), f"cloudx-db-{i.id}"
        try:
            made = api.call("object", "POST", "/buckets", {"name": bucket}, ok=(201, 409)) or {}
            bucket_id = made.get("id") or api.call("object", "GET", f"/buckets/{bucket}")["id"]   # it had logs before
        except provision.Failure as exc:
            raise HTTPException(502, str(exc)) from None
        db.refresh(i, with_for_update=True)
        if not i.log_series:
            _new_series(db, i, bucket_id)
    i.keep_days = body.keep_days
    if not i.backup_every_hours:
        i.backup_every_hours, i.backup_keep = 24, body.keep_days
    changed = event(i, current, change="pitr", keep_days=body.keep_days)
    db.commit()
    publish_event("database.update", changed)
    return _out(i)

@app.delete("/instances/{iid}/pitr")
def disable_pitr(iid: str, current: Caller("pitr:disable"), db: DB):
    """No more logs. What there is stays usable for as long as its backups are there; the backup schedule stays too."""
    i = _get(db, iid, current, write=True)
    if i.log_series:
        i.log_series = i.keep_days = None
        changed = event(i, current, change="pitr", keep_days=None)
        db.commit()
        publish_event("database.update", changed)
    return _out(i)

def _series(db: Session, iid: str, current: dict) -> list[LogSeries]:
    """Of an instance, which may be gone."""
    found = list(db.scalars(select(LogSeries).where(LogSeries.instance_id == iid).order_by(LogSeries.created_at)))
    if not found or not can_see(current, found[0].project_id):
        _get(db, iid, current)   # 404 when there is no such instance
        return []
    return found

@app.get("/instances/{iid}/restorable")
def show_restorable(iid: str, current: Caller("pitr:show"), db: DB):
    """The times that `restore-to-time` takes, also after the instance was deleted. There is a gap where logs were lost, or not wanted."""
    ranges = _ranges(db, *(s.id for s in _series(db, iid, current)))
    return {"instance_id": iid, "ranges": sorted(ranges.values(), key=lambda r: r["from"])}

class RestoreToTimeIn(RestoreIn):
    time: datetime

    @field_validator("time")
    @classmethod
    def _time(cls, v):
        return _naive(v).replace(microsecond=0)

@app.post("/instances/{iid}/restore-to-time", status_code=201)
def restore_to_time(iid: str, body: RestoreToTimeIn, request: Request, current: Caller("pitr:restore"), db: DB):
    """A new instance as this one was at that second. This one is not touched, and may be gone."""
    series = _series(db, iid, current)
    if series and not owns(current, series[0].project_id):
        raise HTTPException(403, "Not allowed")
    b = db.scalar(select(Backup).join(LogSeries, LogSeries.id == Backup.log_series).where(
        LogSeries.id.in_([s.id for s in series]), Backup.status == "available", Backup.from_at <= body.time, LogSeries.until >= body.time).order_by(Backup.from_at.desc()).limit(1))
    if not b:
        ranges = sorted(_ranges(db, *(s.id for s in series)).values(), key=lambda r: r["from"])
        raise HTTPException(409, "That time cannot be restored; what can be restored: " + (", ".join(f"{r['from']} to {r['until']}" for r in ranges[-5:]) or "nothing yet"))
    return _restore(db, b, body, request, current, until=body.time)

# ── replicas: see replicas.py ──

class RebuildIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    flavor: str | None = Field(None, min_length=1, max_length=255)
    image: str | None = Field(None, min_length=1, max_length=255)   # when that of the primary is gone; the version of the engine has to be the same

class ReplicaIn(RebuildIn):
    name: str

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        return check_name(v)

def _spec(i: Instance, **more) -> dict:
    return {"engine": i.engine, "backend": "vm", "storage": "block", "network_id": i.network_id, "size_gb": i.size_gb, "image": i.image, "flavor": i.flavor,
            "allowed_cidr": i.allowed_cidr, "public_url": PUBLIC_URL, **more}

@app.post("/instances/{iid}/replicas", status_code=201)
def create_replica(iid: str, body: ReplicaIn, request: Request, current: Caller("replica:create"), db: DB):
    """A copy that can be read from, and follows its primary. The first one gives the group an address that stays when the primary changes."""
    p = _get(db, iid, current, write=True)
    if p.backend != "vm" or p.storage != "block":
        raise HTTPException(422, "replicas are only possible for a vm with block storage")
    _guest(db, iid, current, write=True)
    _check_quota(db, p.project_id)
    db.refresh(p, with_for_update=True)
    _settled(db, p)
    _no_replica(p)
    if len(replicas.of(here, db, p)) >= replicas.MOST:
        raise HTTPException(409, f"A database has {replicas.MOST} replicas at most")
    i = Instance(name=body.name, project_id=p.project_id, engine=p.engine, backend="vm", storage="block", network_id=p.network_id, size_gb=p.size_gb, image=body.image or p.image,
                 flavor=body.flavor or p.flavor, allowed_cidr=p.allowed_cidr, primary_id=p.id)
    db.add(i)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Database instance name already exists") from None
    if p.settings:   # those of the primary to begin with
        db.add(Task(instance_id=i.id, kind="configure", target="settings/", args={"settings": for_engine(i.engine, p.settings)}))
        i.settings = p.settings
        db.commit()
    publish_event("database.create", event(i, current, primary_id=p.id))
    out = _out(i)
    run_async(replicas.make, here, i.id, make_api(_auth_headers(request)), _spec(i))
    return out

@app.get("/instances/{iid}/replicas")
def list_replicas(iid: str, current: Caller("replica:list"), db: DB):
    """`may_lose`: of how many seconds the changes would be missing if it became the primary now; 0 while the primary answers."""
    p = _get(db, iid, current)
    rows = replicas.of(here, db, p)
    return {"items": [{**_out(x), "may_lose": replicas.may_lose(x, p)} for x in rows]}

class PromoteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    accept_loss: bool = False

@app.post("/instances/{iid}/promote", status_code=202)
def promote_replica(iid: str, request: Request, current: Caller("replica:promote"), db: DB, body: PromoteIn | None = None):
    """It becomes the primary, and the primary one of its replicas. Nothing is lost while the primary answers."""
    i = _guest(db, iid, current)
    _get(db, iid, current, write=True)
    replicas.promote(here, db, i, _auth_headers(request), bool(body and body.accept_loss))
    db.expire_all()
    return _out(i)

@app.post("/instances/{iid}/rebuild", status_code=202)
def rebuild_replica(iid: str, request: Request, current: Caller("replica:rebuild"), db: DB, body: RebuildIn | None = None):
    """A new server with a new copy of the primary, in the place of a replica that cannot follow any more. What only it had is lost."""
    i = _get(db, iid, current, write=True)
    if not i.primary_id:
        raise HTTPException(409, "Only a replica can be made again")
    _settled(db, i)
    p, headers = db.get(Instance, i.primary_id), _auth_headers(request)
    if not db.execute(update(Instance).where(Instance.id == iid, Instance.status.in_(("active", "stopped", "error")), Instance.worker.is_(None)).values(
            status="building", error=None, agent_hash=None, agent_seen_at=None, agent_error=None, seen=None, member=None, synced_at=None, fenced=False,
            size_gb=max(i.size_gb, p.size_gb), flavor=body and body.flavor or i.flavor, image=body and body.image or p.image, beat_at=datetime.utcnow())).rowcount:
        raise HTTPException(409, f"Instance is {i.status}, or something is done to it")
    db.commit()
    db.refresh(i)
    changed, out = event(i, current, change="rebuild"), _out(i)
    publish_event("database.update", changed)
    run_async(replicas.make, here, iid, make_api(headers), _spec(i, again=True))
    return out

@app.get("/internal/stale-errors", dependencies=[InternalAuth])
def stale_errors(hours: float, db: DB):
    """Rows that failed before ever becoming ready and are older than `hours` (the reaper deletes these)."""
    cut = datetime.utcnow() - timedelta(hours=hours)
    rows = db.scalars(select(Instance).where(Instance.status == "error", Instance.ready_at.is_(None), Instance.created_at < cut))
    return {"items": [{"id": r.id, "kind": "database"} for r in rows]}
