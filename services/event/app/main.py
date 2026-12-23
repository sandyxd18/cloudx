"""event-api: the event log of the cloud, and the webhooks that get its events.

The services put their events on the bus (shared/rpc.py, shared/events.py). The processes of event-api take them from one shared queue and
store each once; webhooks.py sends them on. Users can add events of their own.
"""
from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator
from shared import events, outbound, policy
from shared.auth_middleware import OptionalAuth, require_user_or_internal
from shared.cors import cors_origins
from shared.domain import owns, sees_all, visible_projects
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema
from sqlalchemy import and_, delete, func, or_, select, text, true
from sqlalchemy.exc import DataError, DBAPIError, IntegrityError, TimeoutError as PoolTimeout
from sqlalchemy.orm import Session

from . import webhooks
from .db import DB, SessionLocal, engine
from .models import EventLog, WebhookDelivery, WebhookSubscription, value_of

logging.basicConfig(level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
                    format="%(asctime)s [%(name)s] %(levelname)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("event-api")


def init_db():
    require_schema(engine, "event")


app = FastAPI(
    title="CloudX Event API",
    description="Central Event Bus & Webhook Notification Engine for CloudX",
    version="5.3.0",
)

app.add_middleware(RequestIDMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

RETENTION_DAYS = int(os.getenv("EVENT_RETENTION_DAYS", "90"))   # 0: events are kept for ever
SWEEP_INTERVAL = float(os.getenv("EVENT_SWEEP_INTERVAL", "3600"))
BATCH = 1000            # events that one transaction of the sweep removes
LOCK = 724013           # advisory lock: one process sweeps at a time
EMIT_PER_HOUR = 1000    # events that the users of one project may send
EMIT_BYTES = 65536      # size of the payload of one of them

MAX_SUBSCRIPTIONS = 50  # of one project


def _is_admin(user: dict) -> bool:
    return user.get("role") == "admin"


def _check_url(url: str) -> None:
    """The sender checks the address again every time; here the caller learns about it at once."""
    parts = urlparse(url)
    if not parts.hostname:
        raise ValueError("URL has no host")
    try:
        outbound.addresses(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80), webhooks.ALLOW_PRIVATE)
    except outbound.Refused as exc:
        raise ValueError(str(exc)) from None


def persist_event(db: Session, **fields) -> EventLog:
    entry = EventLog(**fields)
    db.add(entry)
    db.flush()
    webhooks.enqueue(db, entry)
    db.commit()
    webhooks.WAKE.set()
    db.refresh(entry)
    return entry


def _when(value) -> datetime:
    """The time of a message; now when it has none, or one that is still to come."""
    now = datetime.now(timezone.utc)
    try:
        return min(datetime.fromtimestamp(float(value), timezone.utc), now)
    except (TypeError, ValueError, OverflowError, OSError):
        return now


def _on_bus_event(msg, body: bytes = b"") -> None:
    """Stores one event. An exception means: try it again later; what can never be stored is logged and dropped."""
    if not isinstance(msg, dict) or not msg.get("type"):
        log.error("an event without a type is dropped: %.200r", body)
        return
    event_type, p = str(msg["type"]), msg.get("payload")
    p = p if isinstance(p, dict) else {}
    resource_type, resource_id = events.resource(event_type, p)
    # a service of 1.0 sends no id: the same bytes are the same event, they hold the time in microseconds
    uid = msg.get("id") or uuid.uuid5(uuid.NAMESPACE_OID, body.decode("utf-8", "replace")).hex
    try:
        with SessionLocal() as db:
            persist_event(db, event_type=event_type, resource_type=resource_type, resource_id=resource_id,
                          project_id=p.get("project_id"), user_id=p.get("user_id"), actor_project_id=p.get("actor_project_id"),
                          payload=json.dumps(p, default=str), event_uid=str(uid), timestamp=_when(msg.get("timestamp")))
    except IntegrityError:
        with SessionLocal() as db:
            if db.scalar(select(EventLog.id).where(EventLog.event_uid == str(uid))) is None:
                raise
        log.info("event %s was delivered again, it is stored already", uid)
    except PoolTimeout:
        raise
    except Exception as exc:
        if isinstance(exc, DBAPIError) and not isinstance(exc, DataError):   # the database is away, full, being upgraded
            raise
        log.exception("event %s of type %s cannot be stored and is dropped", uid, event_type)


# ── Retention ─────────────────────────────────────────────────────────────────

def _drop_old(db: Session) -> int:
    """Remove the events older than RETENTION_DAYS, with the webhook deliveries made of them."""
    cutoff, dropped = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS), 0
    while ids := db.scalars(select(EventLog.id).where(EventLog.timestamp < cutoff).order_by(EventLog.timestamp).limit(BATCH)).all():
        db.execute(delete(WebhookDelivery).where(WebhookDelivery.event_id.in_(ids)))
        db.execute(delete(EventLog).where(EventLog.id.in_(ids)))
        db.commit()
        dropped += len(ids)
    return dropped


def sweep_once() -> None:
    with engine.connect() as lock:
        if engine.dialect.name == "postgresql" and not lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK}):
            return   # another worker or controller is at it
        lock.commit()
        try:
            with SessionLocal() as db:
                webhooks.forget(db)
                if RETENTION_DAYS > 0 and (dropped := _drop_old(db)):
                    log.info("removed %d events older than %d days", dropped, RETENTION_DAYS)
        finally:
            if engine.dialect.name == "postgresql":
                lock.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK})
                lock.commit()


def _sweep_loop() -> None:
    time.sleep(min(SWEEP_INTERVAL, 60))
    while True:
        try:
            sweep_once()
        except Exception:   # a database that is away: try again at the next turn
            log.exception("sweep failed")
        time.sleep(SWEEP_INTERVAL)


_stop_webhooks = None


@app.on_event("startup")
def on_startup():
    global _stop_webhooks
    init_db()
    try:
        from shared.rpc import EVENT_STORE_QUEUE, EventConsumer
        EventConsumer(_on_bus_event, os.getenv("RABBITMQ_URL"), queue=EVENT_STORE_QUEUE).start()  # spawns its own daemon thread
    except Exception:
        log.exception("event consumer not started")
    if SWEEP_INTERVAL > 0:
        threading.Thread(target=_sweep_loop, daemon=True, name="event-sweeper").start()
    _stop_webhooks = webhooks.start()
    log.info("Event API started")


@app.on_event("shutdown")
def on_shutdown():
    if _stop_webhooks:   # lets the requests that are on their way finish
        _stop_webhooks()


# ── Pydantic models ───────────────────────────────────────────────────────────

def _type_names(names: list[str]) -> list[str]:
    """Each once: volume.delete.end, volume.* and *."""
    for n in names:
        if not re.fullmatch(r"(?=.)[A-Za-z0-9_.:-]{0,64}\*?", n):
            raise ValueError(f"'{n[:80]}' is not the name of an event, or the start of one followed by *")
    return list(dict.fromkeys(names))


class WebhookSubscriptionFields(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    endpoint_url: str = Field(max_length=512)
    event_types: list[str] = Field(min_length=1, max_length=100)
    secret: str | None = Field(None, min_length=1, max_length=128)   # none: event-api makes one
    is_active: bool = True

    @field_validator("name", "secret", "endpoint_url")
    @classmethod
    def no_nul(cls, v):
        if v and "\x00" in v:
            raise ValueError("a NUL character is not allowed")
        return v

    @field_validator("event_types")
    @classmethod
    def validate_types(cls, v: list[str]) -> list[str]:
        return _type_names(v)

    @field_validator("endpoint_url")
    @classmethod
    def validate_url(cls, v: str) -> str:
        if not v.startswith(("http://", "https://")):
            raise ValueError("URL must start with http:// or https://")
        _check_url(v)
        return v


class WebhookSubscriptionIn(WebhookSubscriptionFields):
    all_projects: bool = False   # events of the whole cloud, for system admins


class WebhookSubscriptionPatch(WebhookSubscriptionFields):
    """Only what is given changes. `secret: null` makes a new secret, which the answer shows."""
    name: str = Field("", min_length=1, max_length=128)
    endpoint_url: str = Field("", max_length=512)
    event_types: list[str] = Field([], min_length=1, max_length=100)


class WebhookSubscriptionOut(BaseModel):
    id: int
    project_id: str | None
    all_projects: bool
    name: str
    endpoint_url: str
    event_types: list[str]
    has_secret: bool
    is_active: bool
    created_at: datetime


class WebhookSubscriptionCreated(WebhookSubscriptionOut):
    secret: str | None = None   # only when it was just made


def _sub_out(sub: WebhookSubscription) -> dict:
    d = {k: getattr(sub, k) for k in ("id", "all_projects", "name", "endpoint_url", "is_active", "created_at")}
    return {**d, "project_id": sub.project_id or None, "event_types": sub.types, "has_secret": bool(sub.secret)}


class EventEmitIn(BaseModel):
    event_type: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
    resource_type: str = Field("instance", pattern=r"^[A-Za-z0-9_.:-]{1,32}$")
    resource_id: str | None = Field(None, max_length=64)
    project_id: str | None = Field(None, max_length=64)
    user_id: str | None = Field(None, max_length=64)
    payload: dict | list | str | None = None

    @field_validator("event_type")
    @classmethod
    def not_of_a_service(cls, v: str) -> str:
        if v in events.TYPES:
            raise ValueError(f"{v} is sent by CloudX itself; use a name of your own")
        return v

    @field_validator("resource_id", "project_id", "user_id", "payload")
    @classmethod
    def no_nul(cls, v):
        if isinstance(v, str) and "\x00" in v:
            raise ValueError("a NUL character is not allowed")
        return v


class EventLogOut(BaseModel):
    id: int
    event_type: str
    resource_type: str
    resource_id: str | None
    project_id: str | None         # owner of the resource
    user_id: str | None            # who did it, if a user did
    actor_project_id: str | None   # the project that user worked in
    source: str
    payload: Any
    timestamp: datetime

    class Config:
        from_attributes = True

    @field_validator("payload", mode="before")
    @classmethod
    def parsed(cls, v):
        return value_of(v)


class WebhookDeliveryOut(BaseModel):
    id: int
    subscription_id: int
    event_id: int            # in the event log
    event_type: str
    resource_type: str
    resource_id: str | None
    payload: Any
    status: str
    response_code: int | None
    attempts: int
    next_retry_at: datetime | None
    last_error: str | None
    created_at: datetime


# ── API Endpoints ─────────────────────────────────────────────────────────────

def _gate(action: str, authenticate=None):
    return Annotated[dict, Depends(policy.require(action, authenticate))]


Emitter = _gate("event:log:emit")


@app.post("/events/emit", response_model=EventLogOut, status_code=status.HTTP_201_CREATED)
def emit_event(user: Emitter, data: EventEmitIn, db: DB):
    """An event of a user. It is marked as such (source), and cannot carry the name of an event that CloudX sends."""
    admin = _is_admin(user)
    pid = (data.project_id if admin else None) or user.get("project_id")
    if not pid and not admin:
        raise HTTPException(status_code=400, detail="token has no project_id")
    payload = None if data.payload is None else json.dumps(data.payload)
    if payload and len(payload) > EMIT_BYTES:
        raise HTTPException(status_code=413, detail=f"the payload is larger than {EMIT_BYTES} bytes")
    sent = db.scalar(select(func.count()).select_from(EventLog).where(
        EventLog.project_id == pid, EventLog.source == "user", EventLog.timestamp >= datetime.now(timezone.utc) - timedelta(hours=1)))
    if sent >= EMIT_PER_HOUR:   # ponytail: requests at the same moment can go a few over, a lock is not worth it
        raise HTTPException(status_code=429, detail=f"a project may send {EMIT_PER_HOUR} events per hour")
    return persist_event(db, event_type=data.event_type, resource_type=data.resource_type, resource_id=data.resource_id,
                         project_id=pid, user_id=(data.user_id if admin else None) or user.get("sub"),
                         actor_project_id=user.get("project_id"), payload=payload, source="user", event_uid=uuid.uuid4().hex)


@app.post("/events/deliver", status_code=status.HTTP_202_ACCEPTED)
def deliver_event(user: Emitter, data: EventEmitIn, db: DB):
    log_entry = emit_event(user, data, db)
    return {"event_id": log_entry.id, "status": "queued"}


@app.get("/events/types")
def list_event_types(user: OptionalAuth):
    """The events that CloudX itself sends. Users can send others with /events/emit."""
    return {"event_types": [{"type": name, "event_type": name, "resource_type": t.resource_type, "description": t.description}
                            for name, t in events.TYPES.items()]}


def _own_events(user: dict):
    """The condition for the events that the caller may see. Those without a project are for system admins."""
    ids = visible_projects(user)
    return EventLog.project_id.in_(ids) if ids is not None else None


def _types(values: list[str]):
    """volume.delete.end, volume.* and *, repeated or separated by commas."""
    names = [n.strip() for v in values for n in v.split(",") if n.strip()]
    try:
        _type_names(names)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"event_type: {exc}") from None
    return or_(*(EventLog.event_type.startswith(n[:-1], autoescape=True) if n.endswith("*") else EventLog.event_type == n for n in names)) if names else None


@app.get("/events/logs", response_model=list[EventLogOut])
def list_event_logs(
    user: _gate("event:log:list", require_user_or_internal),
    db: DB,
    event_type: Annotated[list[str] | None, Query()] = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
    project_id: str | None = None,
    user_id: str | None = None,
    source: Literal["system", "user"] | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    marker: int | None = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    """Newest first. `marker` is the id of the last event of the page before."""
    q, own = select(EventLog), _own_events(user)
    if own is not None:
        q = q.where(own)
    for column, value in ((EventLog.project_id, project_id), (EventLog.resource_type, resource_type), (EventLog.resource_id, resource_id),
                          (EventLog.user_id, user_id), (EventLog.source, source)):
        if value:
            q = q.where(column == value)
    if since:
        q = q.where(EventLog.timestamp >= since)
    if until:
        q = q.where(EventLog.timestamp <= until)
    if event_type and (wanted := _types(event_type)) is not None:
        q = q.where(wanted)
    if marker is not None:
        last = db.get(EventLog, marker)
        if not last or not owns(user, last.project_id):
            raise HTTPException(status_code=400, detail="marker not found")
        q = q.where(or_(EventLog.timestamp < last.timestamp, and_(EventLog.timestamp == last.timestamp, EventLog.id < last.id)))
    q = q.order_by(EventLog.timestamp.desc(), EventLog.id.desc()).limit(limit).offset(offset)
    return db.execute(q).scalars().all()


@app.get("/events/logs/{event_id}", response_model=EventLogOut)
def get_event_log(user: _gate("event:log:show", require_user_or_internal), event_id: int, db: DB):
    entry = db.get(EventLog, event_id)
    if not entry or not owns(user, entry.project_id):
        raise HTTPException(status_code=404, detail="Event not found")
    return entry


# ── Webhooks ──────────────────────────────────────────────────────────────────

def _visible_subs(user: dict):
    """The condition for the subscriptions that the caller may see. Those of the whole cloud are for system admins."""
    ids = visible_projects(user)
    return true() if ids is None else and_(WebhookSubscription.project_id.in_(ids), WebhookSubscription.all_projects.is_(False))


def _own_sub(user: dict, db: Session, sub_id: int, lock: bool = False) -> WebhookSubscription:
    q = select(WebhookSubscription).where(WebhookSubscription.id == sub_id, _visible_subs(user))
    sub = db.scalar(q.with_for_update() if lock else q)
    if not sub:
        raise HTTPException(status_code=404, detail="Subscription not found")
    return sub


@app.post("/events/subscriptions", response_model=WebhookSubscriptionCreated, status_code=status.HTTP_201_CREATED)
def create_subscription(user: _gate("event:subscription:create"), data: WebhookSubscriptionIn, db: DB):
    """The answer is the only one that has the secret."""
    if data.all_projects and not sees_all(user):
        raise HTTPException(status_code=403, detail="all_projects is for system admins")
    pid = user.get("project_id") or ""
    if not pid and not data.all_projects:
        raise HTTPException(status_code=400, detail="token has no project_id")
    if db.scalar(select(func.count()).select_from(WebhookSubscription).where(WebhookSubscription.project_id == pid)) >= MAX_SUBSCRIPTIONS:
        raise HTTPException(status_code=413, detail=f"a project can have {MAX_SUBSCRIPTIONS} subscriptions")
    sub = WebhookSubscription(project_id=pid, all_projects=data.all_projects, name=data.name, endpoint_url=data.endpoint_url,
                              event_types=",".join(data.event_types), secret=data.secret or secrets.token_urlsafe(32), is_active=data.is_active)
    db.add(sub)
    db.commit()
    db.refresh(sub)
    return {**_sub_out(sub), "secret": sub.secret}


@app.get("/events/subscriptions", response_model=list[WebhookSubscriptionOut])
def list_subscriptions(user: _gate("event:subscription:list"), db: DB, project_id: str | None = None,
                       limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0)):
    """Those of the project of the token, and for a system admin those of the whole cloud; or those of `project_id`."""
    q, pid = select(WebhookSubscription).where(_visible_subs(user)), user.get("project_id")
    if project_id:
        q = q.where(WebhookSubscription.project_id == project_id)
    elif pid:
        q = q.where(or_(WebhookSubscription.project_id == pid, WebhookSubscription.all_projects.is_(True)))
    return [_sub_out(s) for s in db.scalars(q.order_by(WebhookSubscription.id).limit(limit).offset(offset))]


@app.get("/events/subscriptions/{sub_id}", response_model=WebhookSubscriptionOut)
def get_subscription(user: _gate("event:subscription:show"), sub_id: int, db: DB):
    return _sub_out(_own_sub(user, db, sub_id))


@app.patch("/events/subscriptions/{sub_id}", response_model=WebhookSubscriptionCreated)
def update_subscription(user: _gate("event:subscription:update"), sub_id: int, data: WebhookSubscriptionPatch, db: DB):
    sub, given, made = _own_sub(user, db, sub_id, lock=True), data.model_dump(exclude_unset=True), None
    if "event_types" in given:
        given["event_types"] = ",".join(given["event_types"])
    if "secret" in given and given["secret"] is None:
        made = given["secret"] = secrets.token_urlsafe(32)
    for k, v in given.items():
        setattr(sub, k, v)
    db.commit()
    db.refresh(sub)
    webhooks.WAKE.set()
    return {**_sub_out(sub), "secret": made}


@app.delete("/events/subscriptions/{sub_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_subscription(user: _gate("event:subscription:delete"), sub_id: int, db: DB):
    sub = _own_sub(user, db, sub_id, lock=True)   # an event that comes now waits, and then finds it gone
    db.execute(delete(WebhookDelivery).where(WebhookDelivery.subscription_id == sub.id).execution_options(synchronize_session=False))
    db.delete(sub)
    db.commit()


def _deliveries(user: dict):
    return (select(WebhookDelivery, EventLog).join(EventLog, EventLog.id == WebhookDelivery.event_id)
            .join(WebhookSubscription, WebhookSubscription.id == WebhookDelivery.subscription_id).where(_visible_subs(user)))


def _delivery_out(d: WebhookDelivery, e: EventLog) -> dict:
    out = {k: getattr(d, k) for k in ("id", "subscription_id", "event_id", "status", "response_code", "attempts", "last_error", "created_at")}
    return {**out, "next_retry_at": None if d.holder else d.next_retry_at, "event_type": e.event_type, "resource_type": e.resource_type,
            "resource_id": e.resource_id, "payload": value_of(e.payload)}


@app.get("/events/deliveries", response_model=list[WebhookDeliveryOut])
def list_deliveries(user: _gate("event:delivery:list", require_user_or_internal), db: DB, subscription_id: int | None = None,
                    status: Literal["pending", "success", "failed"] | None = None, marker: int | None = None,
                    limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0)):
    """Newest first. `marker` is the id of the last delivery of the page before."""
    if status == "pending" and user.get("sub") == "internal":
        return []   # event-worker of 1.0, which may still run during an upgrade: it would send what this service sends
    q = _deliveries(user)
    for column, value in ((WebhookDelivery.subscription_id, subscription_id), (WebhookDelivery.status, status)):
        if value is not None:
            q = q.where(column == value)
    if marker is not None:
        q = q.where(WebhookDelivery.id < marker)
    return [_delivery_out(d, e) for d, e in db.execute(q.order_by(WebhookDelivery.id.desc()).limit(limit).offset(offset))]


@app.post("/events/deliveries/{delivery_id}/retry", response_model=WebhookDeliveryOut)
def retry_delivery(user: _gate("event:delivery:retry"), delivery_id: int, db: DB):
    """Send it again now, with five new attempts."""
    found = db.execute(_deliveries(user).where(WebhookDelivery.id == delivery_id).with_for_update(of=WebhookDelivery)).first()
    if not found:
        raise HTTPException(status_code=404, detail="Delivery not found")
    d, e = found
    if db.scalar(select(WebhookDelivery.id).where(WebhookDelivery.id == d.id, webhooks.held(webhooks.now()))):
        raise HTTPException(status_code=409, detail="It is being sent right now")
    d.status, d.attempts, d.next_retry_at, d.holder = "pending", 0, None, None
    db.commit()
    webhooks.WAKE.set()
    return _delivery_out(d, e)


try:
    from shared.metrics import setup_metrics
    setup_metrics(app, "event-api")
except Exception:  # best-effort: /metrics is optional, the API must still start
    pass

@app.get("/health")
def health_check():
    return {"status": "ok", "service": "event-api"}
