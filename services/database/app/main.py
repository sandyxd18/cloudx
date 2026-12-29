from __future__ import annotations
import os
from shared.config import load_service_config
load_service_config("database-api")

"""cloudx database API (Trove/RDS-like): PostgreSQL and MariaDB on a VM or in a container, built from the other CloudX APIs."""

import hmac
import logging
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator, model_validator
from shared.db import make_engine
from sqlalchemy import Boolean, DateTime, Integer, String, UniqueConstraint, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from shared.auth_middleware import CurrentUser, InternalAuth
from shared.catalog_http import install_catalog_error_handler
from shared.cors import cors_origins
from shared.db_cloudinit import PORTS
from shared.db_validate import check_backend_storage, check_cidr, check_engine, check_name, check_password, check_size, gen_password
from shared.domain import can_see, owns, visible_projects
from shared.internal import internal_headers
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema

from . import provision

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg://cloudx:cloudx@127.0.0.1:5432/cloudx")
PUBLIC_URL = os.getenv("DATABASE_PUBLIC_URL", "http://127.0.0.1:8019").rstrip("/")
ADMIN_USER = {"postgresql": "postgres", "mariadb": "root"}
log = logging.getLogger("database-api")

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
    status: Mapped[str] = mapped_column(String, default="building")  # building | active | stopped | error | deleting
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
    worker: Mapped[str | None] = mapped_column(String, nullable=True)       # the thread that works on it, of any database-api
    beat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=datetime.utcnow)  # when that was last heard
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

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
            status="error", error="interrupted by a database-api restart; delete it, and create it again if you need it"))
        db.execute(update(Backup).where(Backup.status == "creating", Backup.volume_backup_id.is_(None), silent(Backup)).values(
            status="error", error="interrupted by a database-api restart"))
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
        with SessionLocal() as db:
            for iid, was, error, rid in mine:
                state = states.get(rid)
                if state not in FOLLOW:
                    continue
                status = FOLLOW[state]
                why = None if status != "error" else f"{what} was deleted" if state is None else f"{what} is in {state}"
                if (status, why) != (was, error):   # and nobody changed it in the meantime
                    db.execute(update(Instance).where(Instance.id == iid, Instance.status == was).values(status=status, error=why))
            db.commit()

def _sweeps() -> None:
    while True:
        time.sleep(30)
        for work in (sweep, watch):
            try:
                work()
            except Exception as exc:  # the database is away for a moment
                log.warning("%s failed: %s", work.__name__, exc)

@app.get("/health")
def health():
    return {"status": "ok"}

def _pid(current: dict) -> str:
    return current.get("project_id") or current.get("tenant_id") or ""   # "" for a domain token: no fixed project

def _out(i: Instance, password: str | None = None) -> dict:
    d = {"id": i.id, "name": i.name, "project_id": i.project_id, "engine": i.engine, "backend": i.backend,
         "storage": i.storage, "status": i.status, "error": i.error, "network_id": i.network_id, "size_gb": i.size_gb,
         "host": i.ip, "port": PORTS[i.engine], "admin_user": ADMIN_USER[i.engine], "allowed_cidr": i.allowed_cidr,
         "backup_every_hours": i.backup_every_hours, "backup_keep": i.backup_keep,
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
def create_instance(body: InstanceIn, request: Request, current: CurrentUser, db: DB):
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
    db.add(i)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Database instance name already exists") from None
    spec = {**body.model_dump(), "password": password, "public_url": PUBLIC_URL}
    run_async(provision.build, SessionLocal, Instance, i.id, make_api(headers), spec)
    return _out(i, password)

@app.get("/instances")
def list_instances(current: CurrentUser, db: DB):
    ids = visible_projects(current)
    q = select(Instance).order_by(Instance.created_at)
    if ids is not None:
        q = q.where(Instance.project_id.in_(ids or [_pid(current)]))
    return {"items": [_out(i) for i in db.scalars(q)]}

@app.get("/instances/{iid}")
def get_instance(iid: str, current: CurrentUser, db: DB):
    return _out(_get(db, iid, current))

@app.delete("/instances/{iid}", status_code=202)
def delete_instance(iid: str, request: Request, current: CurrentUser, db: DB):
    i = _get(db, iid, current, write=True)
    if i.status == "deleting":
        raise HTTPException(409, "Database instance is already being deleted")
    headers = _auth_headers(request)
    i.status, i.error, i.beat_at = "deleting", None, i.beat_at if i.worker else datetime.utcnow()
    db.commit()
    run_async(provision.teardown, SessionLocal, Instance, i.id, make_api(headers))
    return _out(i)

def _power(iid: str, action: str, request: Request, current: dict, db: Session) -> dict:
    i = _get(db, iid, current, write=True)
    want = {"start": "stopped", "stop": "active"}[action]
    if i.status != want:
        raise HTTPException(409, f"Instance is {i.status}; {action} needs {want}")
    api = make_api(_auth_headers(request))
    try:
        if i.backend == "vm":
            api.call("compute", "POST", f"/servers/{i.server_id}/{action}")
        else:
            api.call("container", "POST", f"/containers/{i.container_id}/{action}")
    except provision.Failure as exc:
        raise HTTPException(502, str(exc)) from None
    # not over a delete that came in the meantime
    db.execute(update(Instance).where(Instance.id == iid, Instance.status == want).values(status="stopped" if action == "stop" else "active"))
    db.commit()
    db.refresh(i)
    return _out(i)

@app.post("/instances/{iid}/start")
def start_instance(iid: str, request: Request, current: CurrentUser, db: DB):
    return _power(iid, "start", request, current, db)

@app.post("/instances/{iid}/stop")
def stop_instance(iid: str, request: Request, current: CurrentUser, db: DB):
    return _power(iid, "stop", request, current, db)

@app.post("/internal/db-ready/{iid}")
def db_ready(iid: str, db: DB, x_ready_token: Annotated[str, Header()] = ""):
    """Called by cloud-init in the VM. Only flips a building row to active, with the one-time token."""
    i = db.get(Instance, iid)
    if not i or i.status != "building" or not i.token_hash or not x_ready_token \
            or not hmac.compare_digest(provision.token_hash(x_ready_token), i.token_hash):
        raise HTTPException(403, "Not allowed")
    i.status, i.token_hash, i.ready_at = "active", None, datetime.utcnow()
    db.commit()
    return {"ok": True}


# ── backup / restore (VM + block only: a crash-consistent copy of the data volume) ──

def _bout(b: Backup) -> dict:
    return {"id": b.id, "name": b.name, "instance_id": b.instance_id, "engine": b.engine, "size_gb": b.size_gb,
            "status": b.status, "error": b.error, "scheduled": bool(b.scheduled),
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
def create_backup(iid: str, body: BackupIn, request: Request, current: CurrentUser, db: DB, scheduled: bool = False):
    i = _get(db, iid, current, write=True)
    if i.backend != "vm" or i.storage != "block":
        raise HTTPException(422, "backups are only supported for a vm with block storage")
    if i.status != "active" or not i.volume_id:
        raise HTTPException(409, f"Instance is {i.status}; a backup needs an active instance")
    api = make_api(_auth_headers(request))
    b = Backup(instance_id=i.id, project_id=i.project_id,
               name=body.name or f"{i.name}-backup" + (f"-{datetime.utcnow():%Y%m%d%H%M}" if scheduled else ""), engine=i.engine,
               size_gb=i.size_gb or 1, scheduled=scheduled)
    db.add(b)
    db.commit()
    try:
        b.volume_backup_id = api.call("block", "POST", f"/volumes/{i.volume_id}/backup", {"name": b.name})["id"]
    except provision.Failure as exc:
        db.delete(b)
        db.commit()
        raise HTTPException(502, str(exc)) from None
    db.commit()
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
def set_backup_schedule(iid: str, body: ScheduleIn, current: CurrentUser, db: DB):
    i = _get(db, iid, current, write=True)
    if body.every_hours and (i.backend != "vm" or i.storage != "block"):
        raise HTTPException(422, "backups are only supported for a vm with block storage")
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
        if last is None or last.created_at < now - timedelta(hours=i.backup_every_hours):
            out.append({"id": i.id, "kind": "database"})
    return {"items": out}

@app.get("/internal/backup-expired", dependencies=[InternalAuth])
def backup_expired(db: DB):
    """Scheduled, available backups beyond the instance's `keep` newest. Manual and failed backups are never listed."""
    out = []
    for i in db.scalars(select(Instance).where(Instance.backup_keep.is_not(None))):
        ok = db.scalars(select(Backup).where(Backup.instance_id == i.id, Backup.scheduled.is_(True), Backup.status == "available")
                        .order_by(Backup.created_at.desc()))
        out += [{"id": b.id, "kind": "backup"} for b in list(ok)[i.backup_keep:]]
    return {"items": out}

@app.get("/backups")
def list_backups(current: CurrentUser, db: DB):
    ids = visible_projects(current)
    q = select(Backup).order_by(Backup.created_at)
    if ids is not None:
        q = q.where(Backup.project_id.in_(ids or [_pid(current)]))
    return {"items": [_bout(b) for b in db.scalars(q)]}

@app.get("/backups/{bid}")
def get_backup(bid: str, current: CurrentUser, db: DB):
    return _bout(_get_backup(db, bid, current))

@app.delete("/backups/{bid}", status_code=202)
def delete_backup(bid: str, request: Request, current: CurrentUser, db: DB):
    b = _get_backup(db, bid, current, write=True)
    _hold(db, bid)
    if db.scalar(select(Instance.id).where(Instance.worker.endswith(provision.reads(bid)), Instance.beat_at > datetime.utcnow() - provision.LOST)):
        raise HTTPException(409, "Backup is being restored")
    if b.volume_backup_id:
        try:
            make_api(_auth_headers(request)).call("block", "DELETE", f"/backups/{b.volume_backup_id}", ok=(200, 202, 204, 404))
        except provision.Failure as exc:
            raise HTTPException(502, str(exc)) from None
    db.delete(b)
    db.commit()
    return {"id": bid, "status": "deleting"}

@app.post("/backups/{bid}/restore", status_code=201)
def restore_backup(bid: str, body: RestoreIn, request: Request, current: CurrentUser, db: DB):
    b = _get_backup(db, bid, current, write=True)
    _hold(db, bid)
    if b.status != "available" or not b.volume_backup_id:
        raise HTTPException(409, f"Backup is {b.status}; restore needs an available backup")
    headers = _auth_headers(request)
    password = body.password or gen_password()
    i = Instance(name=body.name, project_id=b.project_id, engine=b.engine, backend="vm", storage="block",
                 network_id=body.network_id, size_gb=b.size_gb, image=body.image, flavor=body.flavor,
                 allowed_cidr=body.allowed_cidr, worker=provision.reads(bid))
    db.add(i)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Database instance name already exists") from None
    spec = {"engine": b.engine, "backend": "vm", "storage": "block", "network_id": body.network_id, "size_gb": b.size_gb,
            "image": body.image, "flavor": body.flavor, "allowed_cidr": body.allowed_cidr, "password": password,
            "public_url": PUBLIC_URL, "backup_volume_id": b.volume_backup_id, "backup_id": bid, "restore": True}
    run_async(provision.build, SessionLocal, Instance, i.id, make_api(headers), spec)
    return _out(i, password)

@app.get("/internal/stale-errors", dependencies=[InternalAuth])
def stale_errors(hours: float, db: DB):
    """Rows that failed before ever becoming ready and are older than `hours` (the reaper deletes these)."""
    cut = datetime.utcnow() - timedelta(hours=hours)
    rows = db.scalars(select(Instance).where(Instance.status == "error", Instance.ready_at.is_(None), Instance.created_at < cut))
    return {"items": [{"id": r.id, "kind": "database"} for r in rows]}
