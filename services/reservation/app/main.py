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
from typing import Annotated

import requests
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator
from shared.db import make_engine
from sqlalchemy import Boolean, DateTime, Integer, String, UniqueConstraint, false, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from shared import catalog
from shared.auth_middleware import CurrentUser, UserOrInternal
from shared.cors import cors_origins
from shared.refs import path_ref
from shared.domain import owns, visible_projects
from shared.internal import internal_headers
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema
from .room import fits

log = logging.getLogger("reservation-api")

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg://cloudx:cloudx@127.0.0.1:5432/cloudx")
MAX_WINDOW = timedelta(days=30)
NEAR = timedelta(hours=24)   # a lease that starts sooner is admitted beside the servers that run now
POLL = 5                     # seconds between two looks at the clock
AGAIN = 30                   # and between two looks at the slots of the leases that run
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

def _ask(method: str, service: str, path: str, **kw):
    """A request of the service itself, for what concerns the whole cloud."""
    r = requests.request(method, f"{catalog.url(service).rstrip('/')}{path}", headers=internal_headers(), timeout=15, **kw)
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

def keep(db: Session, full: bool) -> None:
    """Start the leases that are due and end those that are over. `full` also looks at the ones that run: what did not fit is tried
    again, slots leave nodes that went down, and slots of leases that are gone are dropped."""
    t = now()
    for x in db.scalars(select(Lease).where(Lease.closed.is_(False), Lease.start_at <= t).order_by(Lease.start_at)).all():
        lease_id = x.id
        try:
            if x.end_at <= t:
                _let_go(x.id)
                x.closed = True
            elif full or x.held is None:
                _hold(x)
            db.commit()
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
    """How many of the servers of the new lease find a place, counted node by node.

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
    for x in db.scalars(select(Lease).where(Lease.start_at < new["end"], Lease.end_at > (now() if near else new["start"]))):
        there = state["leases"].get(x.id, {"slots": {}, "servers": {}}) if near else {"slots": {}, "servers": {}}
        others.append({"id": x.id, "start": x.start_at, "end": x.end_at, "amount": x.amount - len(there["servers"]), "places": there["slots"],
                       "vcpus": x.unit["VCPU"], "ram_mb": x.unit["MEMORY_MB"], "hosts": hosts(x.flavor)})
    return fits(nodes, others, {**new, "hosts": hosts(flavor)})

def _out(x: Lease) -> dict:
    t = now()
    status = ("pending" if t < x.start_at else "expired" if t >= x.end_at else "starting" if x.held is None
              else "active" if x.held >= x.amount else "partial")
    return {"id": x.id, "name": x.name, "project_id": x.project_id, "start_at": x.start_at.isoformat(), "end_at": x.end_at.isoformat(),
            "flavor": x.flavor, "amount": x.amount, "vcpus": x.vcpus, "ram_mb": x.ram_mb, "status": status,
            "held": 0 if status == "expired" else x.held or 0, "used": 0 if status == "expired" else x.used,
            "reason": f"the nodes have room for {x.held} of {x.amount} servers; tried again every {AGAIN} seconds" if status == "partial" else None}

def _utc(v: datetime) -> datetime:
    return v.astimezone(timezone.utc).replace(tzinfo=None) if v.tzinfo else v

class LeaseIn(BaseModel):
    name: str
    start_at: datetime
    end_at: datetime
    flavor: str
    amount: int = Field(1, ge=1, le=100)

    @field_validator("name")
    @classmethod
    def _name(cls, v):
        if not NAME_RE.match(v):
            raise ValueError("name: 1-64 letters, digits, '.', '_' or '-'")
        return v

def _leases(db: Session, start: datetime, end: datetime):
    q = select(Lease).where(Lease.start_at < end, Lease.end_at > start)
    return [(x.start_at, x.end_at, x.vcpus, x.ram_mb) for x in db.scalars(q)]

@app.post("/leases", status_code=201)
def create_lease(data: LeaseIn, request: Request, current: CurrentUser, db: DB):
    if not owns(current, _pid(current)):
        raise HTTPException(403, "Not allowed")
    start, end = _utc(data.start_at), _utc(data.end_at)
    if start < now() - timedelta(minutes=1):
        raise HTTPException(422, "start_at is in the past")
    if end <= start or end - start > MAX_WINDOW:
        raise HTTPException(422, "end_at must be after start_at, at most 30 days later")
    fl = _call(request, "compute", f"/flavors/{path_ref(data.flavor)}")
    v, r = fl["vcpus"] * data.amount, fl["ram_mb"] * data.amount
    state = _state()
    if db.get_bind().dialect.name == "postgresql":  # two admissions at once must not both see the same free capacity
        db.execute(text("SELECT pg_advisory_xact_lock(80230001)"))
    room = _room_for(db, state, {"id": "new", "start": start, "end": end, "amount": data.amount, "vcpus": fl["vcpus"], "ram_mb": fl["ram_mb"]}, fl["name"])
    if room < data.amount:
        raise HTTPException(409, f"Not enough capacity: the nodes have room for {room} of {data.amount} servers of {fl['name']} in that window")
    x = Lease(project_id=_pid(current), name=data.name, start_at=start, end_at=end, flavor=fl["name"], amount=data.amount, vcpus=v, ram_mb=r)
    db.add(x)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Lease name already exists") from None
    if start <= now():
        try:
            _hold(x)
            db.commit()
        except Exception as exc:  # the keeper does it in a moment
            db.rollback()
            log.warning("lease %s could not start at once: %s", x.id, exc)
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
def list_leases(current: CurrentUser, db: DB):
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
def get_lease(ref: str, current: UserOrInternal, db: DB):   # compute-api asks on behalf of the user
    [out] = _live([_out(_get(db, ref, current))])
    return {"servers": [], **out}

@app.delete("/leases/{ref}", status_code=204)
def delete_lease(ref: str, current: CurrentUser, db: DB):
    x = _get(db, ref, current)
    if not owns(current, x.project_id):
        raise HTTPException(403, "Not allowed")
    lease_id, held = x.id, x.held is not None and not x.closed
    db.delete(x)
    db.commit()
    if held:
        try:
            _let_go(lease_id)
        except UPSTREAM as exc:  # the keeper drops slots of leases that are gone
            log.warning("lease %s is deleted, its slots go later: %s", lease_id, exc)

@app.get("/capacity")
def capacity(current: CurrentUser, db: DB, start: datetime | None = None, end: datetime | None = None):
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
