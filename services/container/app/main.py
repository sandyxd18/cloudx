from __future__ import annotations
import os
from shared.config import load_service_config
load_service_config("container-api")

"""cloudx container API (Zun-like): single containers on compute nodes with a tenant OVN port. container-worker runs them."""

import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

import requests
from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from sqlalchemy import JSON, Boolean, DateTime, Float, Integer, String, Text, UniqueConstraint, delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from shared import catalog, console_token, key_client, policy, segments
from shared.auth_middleware import InternalAuth
from shared.cors import cors_origins
from shared.db import make_engine
from shared.ct_validate import check_command, check_data_path, check_env, check_image, check_limits, check_registry, registry_of
from shared.domain import can_see, check_domain_caps, lock_domain, owns, visible_projects
from shared.events import about
from shared.internal import internal_headers, on_behalf_headers
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema

from . import mounts as mnt

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg://cloudx:cloudx@127.0.0.1:5432/cloudx")
AUTH_API_URL = os.getenv("AUTH_API_URL", "http://auth-api:8000").rstrip("/")
HOST_TTL = timedelta(seconds=30)
EXEC_TTL = 60   # seconds in which the link to a command in a container has to be opened
HOST_LOST = timedelta(minutes=5)   # from then on a container of this node can be deleted without it
NAME = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,62}\Z")
LOG_CAP = 16 * 1024
log = logging.getLogger("container-api")

engine = make_engine(DATABASE_URL)
SessionLocal = sessionmaker(bind=engine)

class Base(DeclarativeBase):
    pass

def new_id() -> str:
    return str(uuid.uuid4())

def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)

class Container(Base):
    __tablename__ = "ct_containers"
    __table_args__ = (UniqueConstraint("project_id", "name"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String)
    project_id: Mapped[str] = mapped_column(String, index=True)
    image: Mapped[str] = mapped_column(String)
    command: Mapped[list] = mapped_column(JSON, default=list)
    env: Mapped[dict] = mapped_column(JSON, default=dict)
    cpu: Mapped[float] = mapped_column(Float)
    memory_mb: Mapped[int] = mapped_column(Integer)
    network_id: Mapped[str] = mapped_column(String)
    subnet_id: Mapped[str | None] = mapped_column(String, nullable=True)
    port_id: Mapped[str | None] = mapped_column(String, nullable=True)
    port_name: Mapped[str | None] = mapped_column(String, nullable=True)
    ip: Mapped[str | None] = mapped_column(String, nullable=True)
    mac: Mapped[str | None] = mapped_column(String, nullable=True)
    prefix: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gateway: Mapped[str | None] = mapped_column(String, nullable=True)
    dns: Mapped[list] = mapped_column(JSON, default=list)
    data_path: Mapped[str | None] = mapped_column(String, nullable=True)
    host: Mapped[str] = mapped_column(String, index=True)
    status: Mapped[str] = mapped_column(String, default="creating")  # creating | running | stopped | error | deleting
    want: Mapped[str] = mapped_column(String, default="running")  # running | stopped | deleting
    logs: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    restart_policy: Mapped[str] = mapped_column(String, default="always", server_default="always")  # always | on-failure | no
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)  # of the last run, when it has ended
    registry_id: Mapped[str | None] = mapped_column(String, nullable=True)  # the login that its image is pulled with
    mounts: Mapped[list | None] = mapped_column(JSON, nullable=True)  # volumes and shares, see mounts.py
    ready_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # first time it was usable; the reaper never deletes these
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

class Host(Base):
    __tablename__ = "ct_hosts"
    host: Mapped[str] = mapped_column(String, primary_key=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime)
    memory_mb: Mapped[int | None] = mapped_column(Integer, nullable=True)  # what it gives to containers; None: it does not say
    mounts: Mapped[bool | None] = mapped_column(Boolean, nullable=True)  # its worker knows volumes and shares; an older one would leave them out
    exec_url: Mapped[str | None] = mapped_column(String, nullable=True)  # where commands in its containers are reached

class Exec(Base):
    """A command that a user asked for and has not opened yet. It goes when the node takes it: a link works once."""
    __tablename__ = "ct_execs"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    container_id: Mapped[str] = mapped_column(String)
    host: Mapped[str] = mapped_column(String)
    command: Mapped[list] = mapped_column(JSON)
    tty: Mapped[bool] = mapped_column(Boolean)
    expires_at: Mapped[datetime] = mapped_column(DateTime)

class Registry(Base):
    """A login at an image registry. Its password is only in key-manager."""
    __tablename__ = "ct_registries"
    __table_args__ = (UniqueConstraint("project_id", "name"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String)
    project_id: Mapped[str] = mapped_column(String, index=True)
    domain: Mapped[str] = mapped_column(String)
    username: Mapped[str] = mapped_column(String)
    secret_id: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

app = FastAPI(title="cloudx container-api", version="1.0.0")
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

@app.on_event("startup")
def startup():
    require_schema(engine, "container")

@app.get("/health")
def health():
    return {"status": "ok"}

Caller = lambda action, kind="container": Annotated[dict, Depends(policy.require(f"container:{kind}:{action}"))]   # noqa: E731
_rpc = None

def publish_event(event_type: str, payload: dict) -> None:
    """Never raises: a broker that is away does not fail a container."""
    global _rpc
    try:
        if _rpc is None:
            from shared.rpc import RPCClient
            _rpc = RPCClient()
        _rpc.publish_event(event_type, payload)
    except Exception as exc:
        log.warning("event %s not sent: %s", event_type, exc)

def _event(c: Container, current: dict | None = None, **more) -> dict:
    """The payload of an event about a container; make it before the commit."""
    return {"container_id": c.id, "name": c.name, "image": c.image, "host": c.host, **about(c.project_id, current), **more}

def _pid(current: dict) -> str:
    return current.get("project_id") or current.get("tenant_id") or ""   # "" for a domain token: no fixed project

def _net(method: str, path: str, caller: dict | None = None, **kw) -> dict:
    """Call networking as the internal caller; with `caller`, as that user (X-Caller-Claims), so networking judges the names it was given."""
    try:
        identity = on_behalf_headers(caller) if caller is not None else internal_headers()
    except ValueError as exc:  # the claims do not fit in the header: networking would read the call as anonymous
        raise HTTPException(400, "caller identity cannot be sent to a peer service") from exc
    headers = {**kw.pop("headers", {}), "Content-Type": "application/json", **identity}
    r = requests.request(method, f"{catalog.url('network').rstrip('/')}{path}", headers=headers, timeout=15, **kw)
    r.raise_for_status()
    return r.json() if r.content else {}


def _refused(exc: Exception) -> HTTPException | None:
    """Networking's own refusal, passed on as is: 404 (`<label> not found`) for a name the caller may not use, 400 and 409 for
    a port it will not make (on a routed network: no subnet named, or a node that does not reach the segment)."""
    response = getattr(exc, "response", None)
    if isinstance(exc, requests.HTTPError) and response is not None and response.status_code in (400, 404, 409):
        try:
            return HTTPException(response.status_code, response.json().get("detail", "refused by networking"))
        except ValueError:
            return HTTPException(response.status_code, "not found" if response.status_code == 404 else "refused by networking")
    return None


def _check_subnet(network: str, subnet_id: str, caller: dict) -> None:
    """The named subnet must be on the named network, which networking resolves as the caller (404 when the caller may not use it)."""
    net = _net("GET", f"/networks/{network}", caller=caller)
    subnet = _net("GET", f"/subnets/{subnet_id}")
    if subnet.get("network_id") != net.get("id"):
        raise HTTPException(404, "subnet not found")

def _release_port(port_id: str | None) -> bool:
    if not port_id:
        return True
    try:
        _net("DELETE", f"/ports/{port_id}")
    except (requests.RequestException, catalog.CatalogError) as exc:
        if getattr(getattr(exc, "response", None), "status_code", None) != 404:
            log.warning("failed to release port %s: %s", port_id, exc)
            return False
    return True

def _live(db: Session, ttl: timedelta = HOST_TTL) -> set[str]:
    return set(db.scalars(select(Host.host).where(Host.seen_at > now() - ttl)))

def _out(c: Container, live: set[str]) -> dict:
    status = c.status if c.host in live or c.status == "deleting" else "unknown"   # nobody can say how it is
    return {"id": c.id, "name": c.name, "project_id": c.project_id, "image": c.image, "command": c.command, "env": c.env,
            "cpu": c.cpu, "memory_mb": c.memory_mb, "network_id": c.network_id, "port_id": c.port_id, "ip": c.ip, "host": c.host, "data_path": c.data_path,
            "restart_policy": c.restart_policy, "exit_code": c.exit_code, "registry_id": c.registry_id, "mounts": mnt.shown(c.mounts), "status": status, "error": c.error, "created_at": c.created_at.isoformat()}


USED = {"max_containers": func.count(), "max_container_vcpus": func.coalesce(func.sum(Container.cpu), 0), "max_container_ram_mb": func.coalesce(func.sum(Container.memory_mb), 0)}

def _check_quota(db: Session, project_id: str, last: bool = True, **more: float) -> None:
    """413 when the project, or its domain, would have more than it may. What is being deleted does not count.
    `last`: nobody else gets room in the project until the commit; not for a look before something that takes time."""
    try:
        r = requests.get(f"{AUTH_API_URL}/internal/projects/{project_id}/quota", headers=internal_headers(), timeout=5)
        r.raise_for_status()
        limits = r.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("quota check skipped (auth-api): %s", exc)   # fails open like the other services
        return

    def used(key: str, ids: list[str]) -> float:
        return db.scalar(select(USED[key]).select_from(Container).where(Container.project_id.in_(ids), Container.want != "deleting"))
    more = {k: n for k, n in more.items() if n > 0}
    if last:
        lock_domain(db, f"container:{project_id}")
    check_domain_caps(db, limits.get("domain"), {k: (lambda ids, k=k: used(k, ids), n) for k, n in more.items()})
    for key, n in more.items():
        if (cap := limits.get(key)) is not None and (have := used(key, [project_id])) + n > cap:
            raise HTTPException(413, f"Quota exceeded: {key} is {cap}, {have:g} in use, {n:g} more asked")

def _get(db: Session, ref: str, current: dict, write: bool = False) -> Container:
    """By id, or by name in the project of the caller."""
    c = db.get(Container, ref) or db.scalar(select(Container).where(Container.name == ref, Container.project_id == _pid(current)))
    if not c or not can_see(current, c.project_id):
        raise HTTPException(404, "Container not found")
    if write and not owns(current, c.project_id):
        raise HTTPException(403, "Not allowed")
    return c

def _segment_hosts(network: str, subnet_id: str | None, caller: dict) -> list[str] | None:
    """The nodes that reach the segment of the network (or of the named subnet), None when it is not routed."""
    params = [("subnet", subnet_id)] if subnet_id else [("network", _net("GET", f"/networks/{network}", caller=caller)["id"])]
    return segments.ask(_net, params)


def _free(db: Session, hosts: list[str]) -> dict[str, int | None]:
    """The memory that each node has left for containers; None for one that does not say how much it gives."""
    used = dict(db.execute(select(Container.host, func.sum(Container.memory_mb)).where(Container.want != "deleting").group_by(Container.host)).all())
    return {h.host: None if h.memory_mb is None else h.memory_mb - used.get(h.host, 0) for h in db.scalars(select(Host).where(Host.host.in_(hosts)))}


def _check_room(db: Session, host: str, more_mb: int) -> None:
    """409 when the node cannot have this much more. Until the commit nobody else gets memory there."""
    lock_domain(db, f"container:node:{host}")
    free = _free(db, [host]).get(host)
    if more_mb > 0 and free is not None and more_mb > free:
        raise HTTPException(409, f"{host} has only {max(free, 0)} MB of memory left for containers")


def _pick_host(db: Session, reach: list[str] | None, memory_mb: int, mounting: bool = False, near: str | None = None) -> str:
    """The node with the most memory left, then the one with the fewest containers. First of all `near`, which has the volume."""
    live = list(_live(db))
    if not live:
        raise HTTPException(503, "No container host is online")
    live = segments.reaching(live, reach)
    if not live:
        raise HTTPException(409, "no online container host reaches a segment of this routed network")
    if mounting:
        live = list(db.scalars(select(Host.host).where(Host.host.in_(live), Host.mounts)))
        if not live:
            raise HTTPException(409, "no container host can mount volumes and shares: update container-worker")
    load = {h: 0 for h in live}
    for host, n in db.execute(select(Container.host, func.count()).where(Container.want != "deleting").group_by(Container.host)):
        if host in load:
            load[host] = n
    free = _free(db, live)
    room = [h for h in sorted(load) if free[h] is None or free[h] >= memory_mb]
    if not room:
        raise HTTPException(409, f"no container host has {memory_mb} MB of memory left")
    return min(room, key=lambda h: (h != near, -(free[h] or 0), load[h]))

RestartPolicy = Literal["always", "on-failure", "no"]

def check_name(v: str) -> str:
    if not NAME.match(v):
        raise ValueError("name: 1 to 63 letters, digits, '_', '.' or '-', and a letter or digit first")
    return v

class ContainerPatch(BaseModel):
    """What changes without a new container. The limits change while it runs."""
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    cpu: float | None = None
    memory_mb: int | None = None
    restart_policy: RestartPolicy | None = None

    @model_validator(mode="after")
    def _given(self):
        if not self.model_fields_set or any(getattr(self, f) is None for f in self.model_fields_set):
            raise ValueError("give at least one of name, cpu, memory_mb and restart_policy, and none of them null")
        if self.name is not None:
            check_name(self.name)
        return self

class ContainerIn(BaseModel):
    name: str
    image: str
    network_id: str
    subnet_id: str | None = None
    command: list[str] = []
    env: dict[str, str] = {}
    cpu: float = 0.5
    memory_mb: int = 128
    security_group_ids: list[str] = []
    data_path: str | None = None
    restart_policy: RestartPolicy = "always"
    registry: str | None = None   # name or id of a registry login, for a private image
    mounts: list[mnt.MountIn] = []

    @model_validator(mode="after")
    def _mounts(self):
        mnt.check(self.mounts, self.data_path)
        return self

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        return check_name(v)

    @field_validator("data_path")
    @classmethod
    def _data_path(cls, v):
        return check_data_path(v) if v is not None else v

    @field_validator("image")
    @classmethod
    def _image(cls, v):
        return check_image(v)

    @field_validator("env")
    @classmethod
    def _env(cls, v):
        return check_env(v)

    @field_validator("command")
    @classmethod
    def _command(cls, v):
        if len(v) > 50 or any(len(a) > 1024 or "\0" in a for a in v):
            raise ValueError("command: at most 50 arguments of 1024 characters")
        return v

    @field_validator("memory_mb")
    @classmethod
    def _mem(cls, v):
        return v

def _check(cpu: float, memory_mb: int) -> None:
    try:
        check_limits(cpu, memory_mb)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None

@app.post("/containers", status_code=201)
def create_container(body: ContainerIn, current: Caller("create"), db: DB):
    _check(body.cpu, body.memory_mb)
    login = _registry(db, body.registry, current) if body.registry else None
    if login and registry_of(body.image) != login.domain:
        raise HTTPException(422, f"registry {login.name} is a login at {login.domain}, but {body.image} comes from {registry_of(body.image)}")
    wanted = {"max_containers": 1, "max_container_vcpus": body.cpu, "max_container_ram_mb": body.memory_mb}
    _check_quota(db, _pid(current), last=False, **wanted)
    try:
        if body.subnet_id:
            _check_subnet(body.network_id, body.subnet_id, current)
        reach = _segment_hosts(body.network_id, body.subnet_id, current)
    except (requests.RequestException, catalog.CatalogError, KeyError) as exc:
        if (refused := _refused(exc)) is not None:
            raise refused from None
        raise HTTPException(503, f"cannot ask networking which nodes reach the network: {exc}") from None
    wants, near = mnt.find(body.mounts, _pid(current), current)
    host = _pick_host(db, reach, body.memory_mb, bool(wants), near)
    # the node names the subnet on a routed network (networking picks the one of its segment); elsewhere it changes nothing
    payload = {"name": f"ct-{new_id()}", "network": body.network_id, "device_owner": "cloudx:container", "host": host}
    if body.subnet_id:
        payload["fixed_ips"] = [{"subnet_id": body.subnet_id}]
    if body.security_group_ids:
        payload["security_group_ids"] = body.security_group_ids
    port = None
    try:
        port = _net("POST", "/ports", caller=current, json=payload)
        fixed = port["fixed_ips"][0]
        subnet = _net("GET", f"/subnets/{fixed['subnet_id']}")
    except (requests.RequestException, catalog.CatalogError, KeyError, IndexError, ValueError) as exc:
        _release_port((port or {}).get("id"))
        if (refused := _refused(exc)) is not None:
            raise refused from None
        log.error("container port allocation failed: %s", exc)
        raise HTTPException(502, f"Port allocation failed: {exc}") from None
    cid = new_id()

    def undo() -> None:
        db.rollback()   # nobody waits while the port goes
        mnt.give_back(wants, cid)
        _release_port(port["id"])
    try:
        mnt.take(wants, cid, fixed["ip_address"], current)
        _check_quota(db, _pid(current), **wanted)   # again: others came in while the port was made
        _check_room(db, host, body.memory_mb)
    except HTTPException:
        undo()
        raise
    c = Container(id=cid, mounts=wants, name=body.name, project_id=_pid(current), image=body.image, command=body.command, env=body.env,
                  cpu=body.cpu, memory_mb=body.memory_mb, network_id=body.network_id, subnet_id=fixed["subnet_id"],
                  port_id=port["id"], port_name=port.get("logical_port_name") or port["name"], ip=fixed["ip_address"], mac=port["mac_address"],
                  prefix=int(subnet["cidr"].split("/")[1]), gateway=subnet.get("gateway_ip"),
                  dns=subnet.get("dns_nameservers") or [], data_path=body.data_path, restart_policy=body.restart_policy, host=host, registry_id=login.id if login else None)
    db.add(c)
    try:
        db.commit()
    except IntegrityError:
        undo()
        raise HTTPException(409, "Container name already exists") from None
    publish_event("container.create", _event(c, current))
    return _out(c, _live(db))

@app.get("/containers")
def list_containers(current: Caller("list"), db: DB):
    ids = visible_projects(current)
    q = select(Container).order_by(Container.created_at)
    if ids is not None:
        q = q.where(Container.project_id.in_(ids or [_pid(current)]))
    live = _live(db)
    return {"items": [_out(c, live) for c in db.scalars(q)]}

@app.get("/internal/containers/{cid}", dependencies=[InternalAuth])
def internal_container(cid: str, db: DB):
    """Whether there is such a container, for block-store."""
    if not (c := db.get(Container, cid)):
        raise HTTPException(404, "Container not found")
    return {"id": c.id, "name": c.name, "project_id": c.project_id, "status": c.status}

@app.get("/internal/containers", dependencies=[InternalAuth])
def internal_containers(db: DB):
    """Every container, for billing."""
    return {"items": [{"id": c.id, "name": c.name, "project_id": c.project_id, "cpu": c.cpu, "memory_mb": c.memory_mb, "status": c.status,
                       "created_at": c.created_at} for c in db.scalars(select(Container))]}

@app.get("/containers/{cid}")
def get_container(cid: str, current: Caller("show"), db: DB):
    return _out(_get(db, cid, current), _live(db))

@app.patch("/containers/{cid}")
def change_container(cid: str, body: ContainerPatch, current: Caller("update"), db: DB):
    c = _get(db, cid, current, write=True)
    if c.want == "deleting":
        raise HTTPException(409, "Container is being deleted")
    new = body.model_dump(exclude_unset=True)
    cpu, memory_mb = new.get("cpu", c.cpu), new.get("memory_mb", c.memory_mb)
    _check(cpu, memory_mb)
    _check_quota(db, c.project_id, max_container_vcpus=cpu - c.cpu, max_container_ram_mb=memory_mb - c.memory_mb)
    _check_room(db, c.host, memory_mb - c.memory_mb)
    for field, value in new.items():
        setattr(c, field, value)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Container name already exists") from None
    return _out(c, _live(db))

@app.get("/containers/{cid}/logs")
def container_logs(cid: str, current: Caller("logs"), db: DB):
    return {"logs": _get(db, cid, current).logs or ""}

class ExecIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    command: list[str] = ["sh"]
    tty: bool = True

    @field_validator("command")
    @classmethod
    def _command(cls, v):
        return check_command(v)

@app.post("/containers/{cid}/exec", status_code=201)
def exec_in_container(cid: str, body: ExecIn, current: Caller("exec"), db: DB):
    """A link, for a WebSocket, that runs a command in the container. It works once, and only for a minute."""
    c = _get(db, cid, current, write=True)
    if c.host not in _live(db):
        raise HTTPException(503, f"{c.host} does not answer")
    if c.status != "running" or c.want == "deleting":
        raise HTTPException(409, f"Container is {c.status}, not running")
    if not (node := db.get(Host, c.host).exec_url):
        raise HTTPException(503, f"{c.host} does not run commands in containers")
    db.execute(delete(Exec).where(Exec.expires_at < now()))
    e = Exec(id=new_id(), container_id=c.id, host=c.host, command=body.command, tty=body.tty, expires_at=now() + timedelta(seconds=EXEC_TTL))
    try:
        token = console_token.issue_exec_token(e.id, node, EXEC_TTL)
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from None
    db.add(e)
    event = _event(c, current)
    db.commit()
    publish_event("container.exec", event)
    base = os.getenv("CONSOLE_BASE_URL", "").strip().rstrip("/")   # the dashboard, when users should not reach the nodes
    return {"url": (f"{base}/container-exec/" if base else f"{node}/exec/").replace("http", "ws", 1) + token, "token": token, "expires_in": EXEC_TTL}

class RedeemIn(BaseModel):
    token: str

@app.post("/internal/ct-agent/{host}/exec", dependencies=[InternalAuth])
def redeem_exec(host: str, body: RedeemIn, db: DB):
    """What the node runs for this token. Of several that ask for the same one, only the first gets it."""
    try:
        sid = console_token.decode(body.token, console_token.EXEC_TYPE)["jti"]
    except (ValueError, KeyError):
        raise HTTPException(403, "invalid or expired token") from None
    e = db.get(Exec, sid)
    if not e or e.host != host or e.expires_at < now():
        raise HTTPException(403, "invalid or expired token")
    out = {"container_id": e.container_id, "command": e.command, "tty": e.tty}
    c = db.get(Container, e.container_id)
    db.expunge(e)
    if not db.execute(delete(Exec).where(Exec.id == sid)).rowcount:
        raise HTTPException(403, "invalid or expired token")
    db.commit()
    if not c or c.host != host or c.want == "deleting":
        raise HTTPException(409, "Container is gone")
    return out

def _set_want(cid: str, want: str, status: str, current: dict, db: Session) -> dict:
    c = _get(db, cid, current, write=True)
    if c.want == "deleting":
        raise HTTPException(409, "Container is being deleted")
    c.want, c.status, c.error, c.exit_code = want, status, None, None
    db.commit()
    return _out(c, _live(db))

@app.post("/containers/{cid}/start")
def start_container(cid: str, current: Caller("start"), db: DB):
    return _set_want(cid, "running", "creating", current, db)

@app.post("/containers/{cid}/stop")
def stop_container(cid: str, current: Caller("stop"), db: DB):
    return _set_want(cid, "stopped", "stopped", current, db)

@app.post("/containers/{cid}/restart")
def restart_container(cid: str, current: Caller("restart"), db: DB):
    c = _get(db, cid, current, write=True)
    if c.want == "deleting":
        raise HTTPException(409, "Container is being deleted")
    c.want, c.status, c.error, c.exit_code = "restart", "creating", None, None
    db.commit()
    return _out(c, _live(db))

@app.delete("/containers/{cid}", status_code=202)
def delete_container(cid: str, current: Caller("delete"), db: DB, force: bool = False):
    """`force`: without its node, when that has been away for 5 minutes. If it comes back it stops the container and keeps its data."""
    c = _get(db, cid, current, write=True)
    if force and c.host in _live(db, HOST_LOST):
        raise HTTPException(409, f"{c.host} was there in the last 5 minutes: delete the container without force")
    if force and (still := mnt.held(c.mounts, c.id)):   # the node may write to them as long as it runs
        raise HTTPException(409, f"{c.host} may still write to the volume(s) {', '.join(still)}: delete the container when the node is back; "
                                 "when it is off for good, an administrator can detach them by force first")
    c.want, c.status = "deleting", "deleting"
    out, gone = _out(c, set()), _event(c, current)
    if force:
        if not mnt.give_back(c.mounts, c.id):
            raise HTTPException(503, "the shares of the container could not be closed to it; try again")
        if not _release_port(c.port_id):
            raise HTTPException(503, "networking does not give the port back; try again")
        db.delete(c)
    db.commit()
    if force:
        publish_event("container.delete", gone)
    return out

@app.get("/internal/ct-agent/{host}", dependencies=[InternalAuth])
def agent_state(host: str, db: DB, memory_mb: int | None = None, exec_url: str | None = None, can_mount: bool = False):
    h = db.get(Host, host)
    if h:
        h.seen_at, h.memory_mb, h.exec_url, h.mounts = now(), memory_mb, exec_url, can_mount
    else:
        db.add(Host(host=host, seen_at=now(), memory_mb=memory_mb, exec_url=exec_url, mounts=can_mount))
    db.commit()
    rows = db.scalars(select(Container).where(Container.host == host)).all()
    logins = {r.id: {"id": r.id, "domain": r.domain, "username": r.username, "secret_id": r.secret_id}
              for r in db.scalars(select(Registry).where(Registry.id.in_({c.registry_id for c in rows if c.registry_id})))}
    return {"containers": [{"id": c.id, "image": c.image, "command": c.command, "env": c.env, "cpu": c.cpu,
                            "memory_mb": c.memory_mb, "port_name": c.port_name, "mac": c.mac, "ip": c.ip,
                            "prefix": c.prefix, "gateway": c.gateway, "dns": c.dns, "data_path": c.data_path, "want": c.want,
                            "status": c.status, "restart_policy": c.restart_policy, "mounts": mnt.for_node(c.mounts),
                            "registry": logins.get(c.registry_id, {"id": c.registry_id}) if c.registry_id else None} for c in rows]}

class ItemIn(BaseModel):
    state: str
    error: str | None = None
    logs: str | None = None
    exit_code: int | None = None
    restarted: bool | None = None   # None: from a worker that does not say

class ReportIn(BaseModel):
    containers: dict[str, ItemIn] = {}

@app.post("/internal/ct-agent/{host}/report", dependencies=[InternalAuth])
def agent_report(host: str, body: ReportIn, db: DB):
    failed, gone = [], []
    for cid, it in body.containers.items():
        c = db.get(Container, cid)
        if not c or c.host != host:
            continue
        if it.state == "deleted":
            if mnt.give_back(c.mounts, c.id) and _release_port(c.port_id):   # else the worker says it again, and nothing is lost
                gone.append(_event(c))
                db.delete(c)
            continue
        if it.logs is not None:
            c.logs = it.logs[-LOG_CAP:]
        if c.want == "deleting":  # a delete request must not be overwritten by a late report
            continue
        if it.state in ("running", "stopped", "error"):
            if it.state == "error" and c.status != "error":
                failed.append(_event(c, reason=it.error))
            c.status, c.error, c.exit_code = it.state, it.error, it.exit_code
            if it.state == "running" and not c.ready_at:
                c.ready_at = now()
            if c.want == "restart" and (it.restarted if it.restarted is not None else it.state == "running"):
                c.want = "running"
    db.commit()
    for payload in failed:
        publish_event("container.error", payload)
    for payload in gone:
        publish_event("container.delete", payload)
    return {"ok": True}

# --- registry logins ---

class RegistryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    domain: str
    username: str = Field(min_length=1, max_length=255)
    password: SecretStr = Field(min_length=1, max_length=4096)

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        return check_name(v)

    @field_validator("domain")
    @classmethod
    def _domain(cls, v):
        return check_registry(v)

    @field_validator("username")
    @classmethod
    def _username(cls, v):
        if ":" in v or not v.isprintable():
            raise ValueError("username: no colon and no control characters")
        return v

class RegistryPatch(BaseModel):
    """Another login at the same registry."""
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=255)
    password: SecretStr = Field(min_length=1, max_length=4096)

    _username = field_validator("username")(RegistryIn._username.__func__)

SECRET_OWNER = "service"   # not the project: its members could read the password in key-manager

def _registry(db: Session, ref: str, current: dict) -> Registry:
    """By id, or by name in the project of the caller."""
    r = db.get(Registry, ref) or db.scalar(select(Registry).where(Registry.name == ref, Registry.project_id == _pid(current)))
    if not r or not owns(current, r.project_id):
        raise HTTPException(404, "Registry not found")
    return r

def _registry_out(r: Registry) -> dict:
    return {"id": r.id, "name": r.name, "project_id": r.project_id, "domain": r.domain, "username": r.username, "created_at": r.created_at.isoformat()}

def _keep(name: str, password: SecretStr) -> str:
    """The id of a new secret in key-manager."""
    try:
        r = requests.post(f"{catalog.url('key-manager').rstrip('/')}/internal/secrets", headers=internal_headers(), timeout=10,
                          json={"project_id": SECRET_OWNER, "name": f"registry-{name}", "payload": password.get_secret_value()})
        if r.status_code == 201:
            return r.json()["id"]
        why = f"answered {r.status_code}"
    except (catalog.CatalogError, requests.RequestException) as exc:
        why = f"is not reachable: {type(exc).__name__}"
    raise HTTPException(502, f"key-manager {why}")

def _drop(secret_id: str) -> None:
    if not key_client.delete_key(secret_id):
        log.warning("secret %s of a registry login is left in key-manager", secret_id)

@app.post("/registries", status_code=201)
def create_registry(body: RegistryIn, current: Caller("create", "registry"), db: DB):
    if db.scalar(select(Registry).where(Registry.name == body.name, Registry.project_id == _pid(current))):
        raise HTTPException(409, "Registry name already exists")
    r = Registry(name=body.name, project_id=_pid(current), domain=body.domain, username=body.username, secret_id=_keep(body.name, body.password))
    db.add(r)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        _drop(r.secret_id)
        raise HTTPException(409, "Registry name already exists") from None
    return _registry_out(r)

@app.get("/registries")
def list_registries(current: Caller("list", "registry"), db: DB):
    ids = visible_projects(current)
    q = select(Registry).order_by(Registry.created_at)
    if ids is not None:
        q = q.where(Registry.project_id.in_(ids or [_pid(current)]))
    return {"items": [_registry_out(r) for r in db.scalars(q)]}

@app.get("/registries/{ref}")
def get_registry(ref: str, current: Caller("show", "registry"), db: DB):
    return _registry_out(_registry(db, ref, current))

@app.put("/registries/{ref}/login")
def change_registry(ref: str, body: RegistryPatch, current: Caller("update", "registry"), db: DB):
    r = _registry(db, ref, current)
    old, r.username, r.secret_id = r.secret_id, body.username, _keep(r.name, body.password)
    db.commit()
    _drop(old)
    return _registry_out(r)

@app.delete("/registries/{ref}", status_code=204)
def delete_registry(ref: str, current: Caller("delete", "registry"), db: DB):
    r = _registry(db, ref, current)
    if n := db.scalar(select(func.count()).select_from(Container).where(Container.registry_id == r.id, Container.want != "deleting")):
        raise HTTPException(409, f"{n} container(s) use this registry")
    secret_id = r.secret_id
    db.delete(r)
    db.commit()
    _drop(secret_id)

@app.get("/internal/stale-errors", dependencies=[InternalAuth])
def stale_errors(hours: float, db: DB):
    """Rows that failed before ever becoming ready and are older than `hours` (the reaper deletes these)."""
    cut = now() - timedelta(hours=hours)
    rows = db.scalars(select(Container).where(Container.status == "error", Container.ready_at.is_(None), Container.created_at < cut))
    return {"items": [{"id": r.id, "kind": "container"} for r in rows]}
