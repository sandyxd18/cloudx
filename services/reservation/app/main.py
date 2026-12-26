from __future__ import annotations
import os
from shared.config import load_service_config
load_service_config("reservation-api")

"""cloudx reservation API (Blazar-like): time-boxed leases of flavor capacity.

While a lease runs, placement keeps room for its servers on the nodes: one slot for each, which only a server of the lease can take.
One process of the service (the leader) makes the slots at the start and drops them at the end (see docs/reservation.md)."""

import logging
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

import requests
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from shared.db import make_engine
from sqlalchemy import Boolean, DateTime, Integer, String, UniqueConstraint, false, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from shared import catalog, policy
from shared.auth_middleware import AUTH_API_URL, InternalAuth, require_user_or_internal
from shared.cors import cors_origins
from shared.refs import path_ref
from shared.domain import check_domain_caps, lock_domain, owns, visible_projects
from shared.events import about
from shared.internal import internal_headers, on_behalf_headers
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema
from .room import fits

log = logging.getLogger("reservation-api")

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg://cloudx:cloudx@127.0.0.1:5432/cloudx")
MAX_WINDOW = timedelta(days=30)
NEAR = timedelta(hours=24)   # a lease that starts sooner is admitted beside the servers that run now
POLL = 5                     # seconds between two looks at the clock
AGAIN = 30                   # and between two looks at the slots of the leases that run
WARN = timedelta(hours=1)    # before the end its owner is told
GRACE = timedelta(minutes=10)   # after the end a server that cannot be deleted now is tried again
LOCK_KEY = 80230002          # pg advisory lock: whoever holds it looks after the leases
NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z")

engine = make_engine(DATABASE_URL)
SessionLocal = sessionmaker(bind=engine)

class Base(DeclarativeBase):
    pass

def new_id() -> str:
    return str(uuid.uuid4())

def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)

class Lease(Base):
    __tablename__ = "rsv_leases"
    __table_args__ = (UniqueConstraint("project_id", "name"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(String, index=True)
    name: Mapped[str] = mapped_column(String)
    start_at: Mapped[datetime] = mapped_column(DateTime)
    end_at: Mapped[datetime] = mapped_column(DateTime)
    flavor: Mapped[str] = mapped_column(String)
    amount: Mapped[int] = mapped_column(Integer)
    vcpus: Mapped[int] = mapped_column(Integer)  # flavor x amount, frozen at creation
    ram_mb: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
    held: Mapped[int | None] = mapped_column(Integer, nullable=True)     # places on the nodes, taken or free; None before the start
    used: Mapped[int] = mapped_column(Integer, default=0, server_default="0")   # those with a server
    closed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())   # ended, and placement knows
    on_end: Mapped[str] = mapped_column(String, default="keep", server_default="keep")     # keep | delete: its servers
    warned_for: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)           # the end that lease.before_end was sent for

    @property
    def unit(self) -> dict:
        """What one server of the lease needs."""
        return {"VCPU": self.vcpus // self.amount, "MEMORY_MB": self.ram_mb // self.amount}

def peak(leases, start: datetime, end: datetime) -> tuple[int, int]:
    """Highest (vcpus, ram_mb) in use at any moment of [start, end) by leases given as (start, end, vcpus, ram_mb)."""
    live = [x for x in leases if x[0] < end and x[1] > start]
    best = (0, 0)
    for t in {start, *(x[0] for x in live if x[0] > start)}:  # usage only rises when a lease starts
        v = r = 0
        for s, e, lv, lr in live:
            if s <= t < e:
                v, r = v + lv, r + lr
        best = (max(best[0], v), max(best[1], r))
    return best

app = FastAPI(title="cloudx reservation-api", version="1.0.0")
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
    require_schema(engine, "reservation")
    start_keeper()

@app.get("/health")
def health():
    return {"status": "ok"}

Caller = lambda action, **kw: Annotated[dict, Depends(policy.require(f"reservation:{action}", **kw))]   # noqa: E731
_rpc = None

def publish_event(event_type: str, payload: dict) -> None:
    """Never raises: a broker that is away does not fail a lease."""
    global _rpc
    try:
        if _rpc is None:
            from shared.rpc import RPCClient
            _rpc = RPCClient()
        _rpc.publish_event(event_type, payload)
    except Exception as exc:
        log.warning("event %s not sent: %s", event_type, exc)

def _pid(current: dict) -> str:
    return current.get("project_id") or current.get("tenant_id") or ""   # "" for a domain token: no fixed project

def _call(request: Request, service: str, path: str):
    """GET as the caller."""
    h = {k: v for k, v in request.headers.items() if k.lower() in ("x-auth-token", "authorization")}
    try:
        base = catalog.url(service).rstrip("/")
        r = requests.get(f"{base}{path}", headers=h, timeout=10)
    except (requests.RequestException, catalog.CatalogError) as exc:
        raise HTTPException(503, f"upstream unreachable: {exc}") from None
    if r.status_code == 404:
        raise HTTPException(404, "not found")
    if not r.ok:
        raise HTTPException(502, f"upstream {base}{path} answered {r.status_code}")
    return r.json()

def _ask(method: str, service: str, path: str, project: str | None = None, **kw):
    """A request of the service itself, for what concerns the whole cloud; with `project`, as a member of that project."""
    headers = on_behalf_headers({"sub": "reservation-api", "role": "member", "project_id": project}) if project else internal_headers()
    r = requests.request(method, f"{catalog.url(service).rstrip('/')}{path}", headers=headers, timeout=15, **kw)
    r.raise_for_status()
    return r.json() if r.content else None

UPSTREAM = (requests.RequestException, catalog.CatalogError, ValueError)

def _hosts(flavor: str) -> dict:
    """{exclude_hosts, only_hosts}: where compute would put a server of this flavor now."""
    return _ask("GET", "compute", "/internal/schedulable-hosts", params={"flavor": flavor})

# ── The keeper: slots in placement while a lease runs ─────────────────────────
def _hold(x: Lease) -> None:
    got = _ask("PUT", "placement", f"/internal/leases/{x.id}", json={
        "project_id": x.project_id, "resources": x.unit, "amount": x.amount, "until": x.end_at.isoformat(), **_hosts(x.flavor)})
    if got["held"] < x.amount and got["held"] != x.held:
        log.warning("lease %s (%s): room for %d of %d servers", x.id, x.name, got["held"], x.amount)
    x.held, x.used = got["held"], len(got["servers"])

def _let_go(lease_id: str) -> None:
    _ask("DELETE", "placement", f"/internal/leases/{lease_id}")

def _event(x: Lease, current: dict | None = None, **more) -> dict:
    """The payload of an event about a lease; make it before the commit."""
    return {"lease_id": x.id, "name": x.name, "flavor": x.flavor, "amount": x.amount, "start_at": x.start_at.isoformat(), "end_at": x.end_at.isoformat(),
            "on_end": x.on_end, **about(x.project_id, current), **more}

def _short(x: Lease) -> str:
    return f"the nodes have room for {x.held} of {x.amount} servers; tried again every {AGAIN} seconds"

def _delete_server(server_id: str, project: str) -> bool:
    """False when it cannot be deleted now: it is locked, or in the middle of something. As a member of the project, because a
    service gets past the lock."""
    try:
        _ask("DELETE", "compute", f"/servers/{server_id}", project=project)
    except requests.HTTPError as exc:
        code = getattr(exc.response, "status_code", None)
        if code is None or code >= 500:
            raise
        return code == 404
    return True

def _finish(x: Lease, t: datetime) -> list:
    servers = sorted((_ask("GET", "placement", "/internal/leases")["leases"].get(x.id) or {"servers": {}})["servers"])
    if x.on_end == "delete":
        servers = [s for s in servers if not _delete_server(s, x.project_id)]
        if servers and t < x.end_at + GRACE:
            _ask("PUT", "placement", f"/internal/leases/{x.id}", json={   # its free places go now, the rest is tried again
                "project_id": x.project_id, "resources": x.unit, "amount": len(servers), "until": x.end_at.isoformat()})
            return []
        if servers:
            log.warning("lease %s (%s) ended, and these servers could not be deleted: %s", x.id, x.name, ", ".join(servers))
    _let_go(x.id)
    x.closed = True
    return [lambda p=_event(x, servers=servers): publish_event("lease.end", p)]

def _step(db: Session, lease_id: str, full: bool) -> None:
    """Do what is due for one lease. Its row is locked, so nobody changes it meanwhile: one that gets a later end keeps its servers."""
    x, t, news = db.get(Lease, lease_id, with_for_update=True, populate_existing=True), now(), []
    if x is None or x.closed or x.start_at > t:
        db.rollback()
        return
    if x.end_at <= t:
        news = _finish(x, t)
    else:
        starts, was_short = x.held is None, x.held is not None and x.held < x.amount
        if starts or full:
            _hold(x)
        if starts:
            news.append(lambda p=_event(x, held=x.held): publish_event("lease.start", p))
        if x.held < x.amount and not was_short:
            news.append(lambda p=_event(x, held=x.held, reason=_short(x)): publish_event("lease.error", p))
        if x.end_at - t <= WARN and x.warned_for != x.end_at:
            x.warned_for = x.end_at
            news.append(lambda p=_event(x, used=x.used): publish_event("lease.before_end", p))
    db.commit()
    for send in news:
        send()

def keep(db: Session, full: bool) -> None:
    """Start the leases that are due and end those that are over. `full` also looks at the ones that run: what did not fit is tried
    again, slots leave nodes that went down, and slots of leases that are gone are dropped."""
    due = db.scalars(select(Lease.id).where(Lease.closed.is_(False), Lease.start_at <= now()).order_by(Lease.start_at)).all()
    db.rollback()
    for lease_id in due:
        try:
            _step(db, lease_id, full)
        except Exception as exc:  # the others go on; this one is tried again
            db.rollback()
            log.warning("lease %s: %s", lease_id, exc)
    if full:
        there = _ask("GET", "placement", "/internal/leases")["leases"]
        db.rollback()  # read the leases after what placement has: one that was made in between is not a stray
        known = set(db.scalars(select(Lease.id).where(Lease.closed.is_(False))))
        for lease_id in set(there) - known:
            log.warning("placement still has slots of lease %s, which is gone", lease_id)
            _let_go(lease_id)

_lock_conn = None

def is_leader() -> bool:
    """True while this process holds the lock; takes it over when it is free (it goes with the connection of the one that had it)."""
    global _lock_conn
    if engine.dialect.name != "postgresql":
        return True
    if _lock_conn is not None:
        try:
            _lock_conn.execute(text("SELECT 1"))
            return True
        except Exception:  # best-effort: the connection is dead and the lock with it, so it is asked for again
            _lock_conn.close()
            _lock_conn = None
    conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    if not conn.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_KEY}):
        conn.close()
        return False
    _lock_conn = conn
    log.warning("this instance now looks after the leases")
    return True

def start_keeper():  # tests replace this
    def loop():
        looked = float("-inf")
        while True:
            time.sleep(POLL)
            try:
                if not is_leader():
                    looked = float("-inf")
                    continue
                full = time.monotonic() - looked >= AGAIN
                if full:
                    looked = time.monotonic()
                with SessionLocal() as db:
                    keep(db, full)
            except Exception as exc:  # one bad round must not end the thread
                log.warning("looking after the leases failed: %s", exc)
    threading.Thread(target=loop, daemon=True).start()

# ── Admission ─────────────────────────────────────────────────────────────────
def _state() -> dict:
    """What the nodes have and what the leases hold on them, from placement."""
    try:
        state = _ask("GET", "placement", "/internal/leases")
    except UPSTREAM as exc:
        raise HTTPException(503, f"placement does not answer: {exc}") from None
    if not state["nodes"]:
        raise HTTPException(503, "Placement reports no VCPU / MEMORY_MB inventory; capacity unknown")
    return state

def _room_for(db: Session, state: dict, new: dict, flavor: str) -> int:
    """How many of the servers of the new lease find a place, counted node by node. A lease that changes is new without itself.

    Servers that run now count when the lease starts within a day; nobody knows which of them will still be there later."""
    near = new["start"] < now() + NEAR
    names, by_flavor = [n["name"] for n in state["nodes"]], {}

    def hosts(ref: str) -> list[str]:
        if ref not in by_flavor:
            try:
                may = _hosts(ref)
            except UPSTREAM as exc:
                raise HTTPException(503, f"compute does not answer: {exc}") from None
            by_flavor[ref] = [n for n in names if n not in may["exclude_hosts"] and (may["only_hosts"] is None or n in may["only_hosts"])]
        return by_flavor[ref]

    nodes = {n["name"]: (n["vcpus"] - n["used_vcpus"] * near, n["ram_mb"] - n["used_ram_mb"] * near) for n in state["nodes"]}
    others = []
    for x in db.scalars(select(Lease).where(Lease.id != new["id"], Lease.start_at < new["end"], Lease.end_at > (now() if near else new["start"]))):
        there = state["leases"].get(x.id, {"slots": {}, "servers": {}}) if near else {"slots": {}, "servers": {}}
        others.append({"id": x.id, "start": x.start_at, "end": x.end_at, "amount": x.amount - len(there["servers"]), "places": there["slots"],
                       "vcpus": x.unit["VCPU"], "ram_mb": x.unit["MEMORY_MB"], "hosts": hosts(x.flavor)})
    return fits(nodes, others, {**new, "hosts": hosts(flavor)})

def _out(x: Lease) -> dict:
    t = now()
    status = ("pending" if t < x.start_at else "expired" if t >= x.end_at else "starting" if x.held is None
              else "active" if x.held >= x.amount else "partial")
    return {"id": x.id, "name": x.name, "project_id": x.project_id, "start_at": x.start_at.isoformat(), "end_at": x.end_at.isoformat(),
            "flavor": x.flavor, "amount": x.amount, "vcpus": x.vcpus, "ram_mb": x.ram_mb, "on_end": x.on_end, "status": status,
            "held": 0 if status == "expired" else x.held or 0, "used": 0 if status == "expired" else x.used,
            "reason": _short(x) if status == "partial" else None}

def _utc(v: datetime) -> datetime:
    return v.astimezone(timezone.utc).replace(tzinfo=None) if v.tzinfo else v

def _name(v: str | None) -> str | None:
    if v is not None and not NAME_RE.match(v):
        raise ValueError("name: 1-64 letters, digits, '.', '_' or '-'")
    return v

class LeaseIn(BaseModel):
    name: str
    start_at: datetime | None = None   # now
    end_at: datetime
    flavor: str
    amount: int = Field(1, ge=1, le=100)
    on_end: Literal["keep", "delete"] = "keep"
    _check = field_validator("name")(_name)

class LeasePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    end_at: datetime | None = None
    amount: int | None = Field(None, ge=1, le=100)
    on_end: Literal["keep", "delete"] | None = None
    _check = field_validator("name")(_name)

    @model_validator(mode="after")
    def _something(self):
        if not self.model_fields_set or any(getattr(self, f) is None for f in self.model_fields_set):
            raise ValueError("give at least one of name, end_at, amount and on_end, and none of them null")
        return self

USED = {"max_leases": func.count(), "max_lease_instances": func.coalesce(func.sum(Lease.amount), 0)}

def _check_quota(db: Session, project_id: str, **more: int) -> None:
    """413 when the project, or its domain, would have more than it may. Leases that ended do not count. Nobody else gets room in the
    project until the commit."""
    try:
        r = requests.get(f"{AUTH_API_URL}/internal/projects/{project_id}/quota", headers=internal_headers(), timeout=5)
        r.raise_for_status()
        limits = r.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("quota check skipped (auth-api): %s", exc)   # fails open like the other services
        return

    def used(key: str, ids: list[str]) -> int:
        return db.scalar(select(USED[key]).select_from(Lease).where(Lease.project_id.in_(ids), Lease.end_at > now()))
    lock_domain(db, f"reservation:{project_id}")
    check_domain_caps(db, limits.get("domain"), {k: (lambda ids, k=k: used(k, ids), n) for k, n in more.items()})
    for key, n in more.items():
        if (cap := limits.get(key)) is not None and (have := used(key, [project_id])) + n > cap:
            raise HTTPException(413, f"Quota exceeded: {key} is {cap}, {have} in use, {n} more asked")

def _one_at_a_time(db: Session) -> None:
    if db.get_bind().dialect.name == "postgresql":  # two admissions at once must not both see the same free capacity
        db.execute(text("SELECT pg_advisory_xact_lock(80230001)"))

def _no_room(room: int, amount: int, flavor: str) -> HTTPException:
    return HTTPException(409, f"Not enough capacity: the nodes have room for {room} of {amount} servers of {flavor} in that window")

def _now_if_due(db: Session, x: Lease, full: bool) -> None:
    """Not wait for the keeper."""
    if x.start_at <= now():
        try:
            _step(db, x.id, full)
        except Exception as exc:  # the keeper does it in a moment
            db.rollback()
            log.warning("lease %s: %s", x.id, exc)

def _leases(db: Session, start: datetime, end: datetime):
    q = select(Lease).where(Lease.start_at < end, Lease.end_at > start)
    return [(x.start_at, x.end_at, x.vcpus, x.ram_mb) for x in db.scalars(q)]

@app.post("/leases", status_code=201)
def create_lease(data: LeaseIn, request: Request, current: Caller("lease:create"), db: DB):
    if not owns(current, _pid(current)):
        raise HTTPException(403, "Not allowed")
    start, end = _utc(data.start_at) if data.start_at else now(), _utc(data.end_at)
    if start < now() - timedelta(minutes=1):
        raise HTTPException(422, "start_at is in the past")
    if end <= start or end - start > MAX_WINDOW:
        raise HTTPException(422, "end_at must be after start_at, at most 30 days later")
    fl = _call(request, "compute", f"/flavors/{path_ref(data.flavor)}")
    v, r = fl["vcpus"] * data.amount, fl["ram_mb"] * data.amount
    state = _state()
    _check_quota(db, _pid(current), max_leases=1, max_lease_instances=data.amount)
    _one_at_a_time(db)
    room = _room_for(db, state, {"id": "new", "start": start, "end": end, "amount": data.amount, "vcpus": fl["vcpus"], "ram_mb": fl["ram_mb"]}, fl["name"])
    if room < data.amount:
        raise _no_room(room, data.amount, fl["name"])
    x = Lease(on_end=data.on_end, project_id=_pid(current), name=data.name, start_at=start, end_at=end, flavor=fl["name"], amount=data.amount, vcpus=v, ram_mb=r)
    db.add(x)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Lease name already exists") from None
    publish_event("lease.create", _event(x, current))
    _now_if_due(db, x, full=False)
    return _out(x)

@app.patch("/leases/{ref}")
def update_lease(ref: str, data: LeasePatch, current: Caller("lease:update"), db: DB):
    x = _get(db, ref, current)
    if not owns(current, x.project_id):
        raise HTTPException(403, "Not allowed")
    x = db.get(Lease, x.id, with_for_update=True, populate_existing=True)   # the keeper waits, or has just ended it
    if x is None:
        raise HTTPException(404, "Lease not found")
    t, unit = now(), x.unit
    if x.end_at <= t:
        raise HTTPException(409, "The lease has ended")
    end, amount = _utc(data.end_at) if data.end_at else x.end_at, data.amount or x.amount
    if end <= max(t, x.start_at) or end - x.start_at > MAX_WINDOW:
        raise HTTPException(422, "end_at must be in the future and after start_at, at most 30 days later")
    if amount != x.amount or end > x.end_at:
        state = _state()
        there = state["leases"].get(x.id) or {"servers": {}, "slots": {}}
        taken = len(there["servers"])
        if amount < taken:
            raise HTTPException(409, f"{taken} servers have places of the lease; delete or shelve some first")
        if amount > x.amount:
            _check_quota(db, x.project_id, max_lease_instances=amount - x.amount)
        if amount > x.amount or end > x.end_at:
            _one_at_a_time(db)
            places, left = {}, amount - taken
            for node, count in there["slots"].items():
                places[node] = min(count, left)
                left -= places[node]
            room = _room_for(db, state, {"id": x.id, "start": x.start_at, "end": end, "amount": amount - taken, "places": places,
                                         "vcpus": unit["VCPU"], "ram_mb": unit["MEMORY_MB"]}, x.flavor)
            if room < amount - taken:
                raise _no_room(room + taken, amount, x.flavor)
    x.name, x.end_at, x.amount, x.on_end = data.name or x.name, end, amount, data.on_end or x.on_end
    x.vcpus, x.ram_mb = unit["VCPU"] * amount, unit["MEMORY_MB"] * amount
    news = _event(x, current, change=sorted(data.model_fields_set))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Lease name already exists") from None
    publish_event("lease.update", news)
    _now_if_due(db, x, full=True)
    return _out(x)

def _live(leases: list[dict]) -> list[dict]:
    """With what placement holds for the ones that run at this moment; without an answer it stays what the keeper saw last."""
    running = [x for x in leases if x["status"] in ("active", "partial")]
    if running:
        try:
            there = _ask("GET", "placement", "/internal/leases")["leases"]
        except UPSTREAM as exc:
            log.warning("placement does not answer: %s", exc)
            return leases
        for x in running:
            now_there = there.get(x["id"]) or {"held": 0, "servers": {}}
            x.update(held=now_there["held"], used=len(now_there["servers"]), servers=sorted(now_there["servers"]))
    return leases

@app.get("/leases")
def list_leases(current: Caller("lease:list"), db: DB):
    ids = visible_projects(current)
    q = select(Lease).order_by(Lease.start_at)
    if ids is not None:
        q = q.where(Lease.project_id.in_(ids or [_pid(current)]))
    return {"items": _live([_out(x) for x in db.scalars(q)])}

def _get(db: Session, ref: str, current: dict) -> Lease:
    x = db.get(Lease, ref) or db.scalar(select(Lease).where(Lease.project_id == _pid(current), Lease.name == ref))
    if not x or (visible_projects(current) is not None and x.project_id not in (visible_projects(current) or [_pid(current)])):
        raise HTTPException(404, "Lease not found")
    return x

@app.get("/leases/{ref}")
def get_lease(ref: str, current: Caller("lease:show", authenticate=require_user_or_internal), db: DB):   # compute-api asks on behalf of the user
    [out] = _live([_out(_get(db, ref, current))])
    return {"servers": [], **out}

@app.delete("/leases/{ref}", status_code=204)
def delete_lease(ref: str, current: Caller("lease:delete"), db: DB):
    x = _get(db, ref, current)
    if not owns(current, x.project_id):
        raise HTTPException(403, "Not allowed")
    lease_id, held, gone = x.id, x.held is not None and not x.closed, _event(x, current)
    db.delete(x)
    db.commit()
    publish_event("lease.delete", gone)
    if held:
        try:
            _let_go(lease_id)
        except UPSTREAM as exc:  # the keeper drops slots of leases that are gone
            log.warning("lease %s is deleted, its slots go later: %s", lease_id, exc)

@app.get("/internal/leases", dependencies=[InternalAuth])
def leases_for_billing(db: DB):
    """The leases that run, with the places that nobody uses: a server pays for its own."""
    t = now()
    there = _state()["leases"]
    out = []
    for x in db.scalars(select(Lease).where(Lease.start_at <= t, Lease.end_at > t, Lease.closed.is_(False))):
        free = sum((there.get(x.id) or {"slots": {}})["slots"].values())
        out.append({"id": x.id, "project_id": x.project_id, "name": x.name, "created_at": x.start_at.isoformat(),
                    "vcpus": x.unit["VCPU"] * free, "ram_mb": x.unit["MEMORY_MB"] * free})
    return {"items": out}

@app.get("/capacity")
def capacity(current: Caller("capacity:show"), db: DB, start: datetime | None = None, end: datetime | None = None):
    s = _utc(start) if start else now()
    e = _utc(end) if end else s + timedelta(hours=1)
    if e <= s or e - s > MAX_WINDOW:
        raise HTTPException(422, "end must be after start, at most 30 days later")
    state = _state()
    pv, pr = peak(_leases(db, s, e), s, e)
    cap_v, cap_r = sum(n["vcpus"] for n in state["nodes"]), sum(n["ram_mb"] for n in state["nodes"])
    uv = ur = 0
    if s < now() + NEAR:   # as at the admission; servers of a lease are in the peak already
        uv, ur = sum(n["used_vcpus"] for n in state["nodes"]), sum(n["used_ram_mb"] for n in state["nodes"])
        for x in db.scalars(select(Lease).where(Lease.id.in_(state["leases"]), Lease.end_at > s)):
            n = len(state["leases"][x.id]["servers"])
            uv, ur = uv - n * x.unit["VCPU"], ur - n * x.unit["MEMORY_MB"]
    return {"start": s.isoformat(), "end": e.isoformat(), "total": {"vcpus": cap_v, "ram_mb": cap_r},
            "used": {"vcpus": uv, "ram_mb": ur}, "reserved_peak": {"vcpus": pv, "ram_mb": pr},
            "free": {"vcpus": max(0, cap_v - uv - pv), "ram_mb": max(0, cap_r - ur - pr)}}
