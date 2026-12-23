from __future__ import annotations
import os
from shared.domain import owns, visible_projects
from shared.db import get_db_url
from shared.config import load_service_config
load_service_config("event-api")

"""
cloudx Event & Webhook API — Central Event Bus & Notification Engine
===================================================================

Service Phase 5.3: menangkap event audit/system dan mengirim webhook.
"""


import json
import logging
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import (
    Boolean, DateTime, ForeignKey, Index, Integer, String, Text,
    and_, create_engine, delete, func, or_, select, text
)
from sqlalchemy.exc import DataError, DBAPIError, IntegrityError, TimeoutError as PoolTimeout
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

from shared import events, outbound, policy
from shared.auth_middleware import OptionalAuth, require_admin_or_internal, require_user_or_internal
from shared.schema import require_schema

from shared.request_id_middleware import RequestIDMiddleware
from shared.cors import cors_origins

log = logging.getLogger("event-api")

DATABASE_URL = get_db_url("cloudx_events", "EVENT_DATABASE_URL")

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


class WebhookSubscription(Base):
    __tablename__ = "event_webhook_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    endpoint_url: Mapped[str] = mapped_column(String(512), nullable=False)
    event_types: Mapped[str] = mapped_column(String(512), nullable=False)  # comma separated or json
    secret: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    deliveries: Mapped[list["WebhookDelivery"]] = relationship("WebhookDelivery", back_populates="subscription", cascade="all, delete-orphan")


class EventLog(Base):
    __tablename__ = "event_logs"
    __table_args__ = (Index("ix_event_logs_project_timestamp", "project_id", "timestamp"),
                      Index("uq_event_logs_event_uid", "event_uid", unique=True))

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    resource_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    resource_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    project_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload: Mapped[str | None] = mapped_column(Text, nullable=True)   # JSON; before 2.0 a user event could hold any text
    event_uid: Mapped[str | None] = mapped_column(String(36), nullable=True)   # of the message; rows of 1.0 have none
    actor_project_id: Mapped[str | None] = mapped_column(String(64), nullable=True)   # of the token of user_id; project_id is the owner
    source: Mapped[str] = mapped_column(String(8), nullable=False, default="system", server_default="system")   # system, user
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True)


class WebhookDelivery(Base):
    __tablename__ = "event_webhook_deliveries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subscription_id: Mapped[int] = mapped_column(Integer, ForeignKey("event_webhook_subscriptions.id"), nullable=False)
    event_id: Mapped[int] = mapped_column(Integer, ForeignKey("event_logs.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending, success, failed
    response_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    subscription: Mapped["WebhookSubscription"] = relationship("WebhookSubscription", back_populates="deliveries")
    event: Mapped["EventLog"] = relationship("EventLog", lazy="joined")

    @property
    def event_type(self) -> str:
        return self.event.event_type

    @property
    def payload(self) -> str | None:
        return self.event.payload

    @property
    def attempt_count(self) -> int:
        return self.attempts


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


DB = Annotated[Session, Depends(get_db)]


def init_db():
    require_schema(engine, "event")


app = FastAPI(
    title="CloudX Event API",
    description="Central Event Bus & Webhook Notification Engine for CloudX",
    version="5.3.0",
)

if RequestIDMiddleware:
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

ALLOW_PRIVATE = os.getenv("EVENT_ALLOW_PRIVATE_WEBHOOKS", "").lower() == "true"


def _is_admin(user: dict) -> bool:
    return user.get("role") == "admin"


def _check_url(url: str) -> None:
    """The worker checks the address again at every delivery; here the caller learns about it at once."""
    parts = urlparse(url)
    if not parts.hostname:
        raise ValueError("URL has no host")
    try:
        outbound.addresses(parts.hostname, parts.port or 443, ALLOW_PRIVATE)
    except outbound.Refused as exc:
        raise ValueError(str(exc)) from None


def persist_event(db: Session, **fields) -> EventLog:
    entry = EventLog(**fields)
    event_type, project_id = entry.event_type, entry.project_id
    db.add(entry)
    db.flush()
    if project_id:
        subs = db.execute(select(WebhookSubscription).where(
            WebhookSubscription.is_active == True, WebhookSubscription.project_id == project_id,
        )).scalars().all()
        for sub in subs:
            types = [t.strip() for t in sub.event_types.split(",")]
            if "*" in types or event_type in types:
                db.add(WebhookDelivery(subscription_id=sub.id, event_id=entry.id, status="pending"))
    db.commit()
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
    if RETENTION_DAYS <= 0:
        return
    with engine.connect() as lock:
        if engine.dialect.name == "postgresql" and not lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK}):
            return   # another worker or controller is at it
        lock.commit()
        try:
            with SessionLocal() as db:
                if dropped := _drop_old(db):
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


@app.on_event("startup")
def on_startup():
    init_db()
    try:
        from shared.rpc import EVENT_STORE_QUEUE, EventConsumer
        EventConsumer(_on_bus_event, os.getenv("RABBITMQ_URL"), queue=EVENT_STORE_QUEUE).start()  # spawns its own daemon thread
    except Exception:
        log.exception("event consumer not started")
    if SWEEP_INTERVAL > 0:
        threading.Thread(target=_sweep_loop, daemon=True, name="event-sweeper").start()
    log.info("Event API started")


# ── Pydantic models ───────────────────────────────────────────────────────────

class WebhookSubscriptionIn(BaseModel):
    name: str
    endpoint_url: str
    event_types: list[str]
    secret: str | None = None
    is_active: bool = True

    @field_validator("endpoint_url")
    @classmethod
    def validate_url(cls, v: str) -> str:
        if not v.startswith(("http://", "https://")):
            raise ValueError("URL must start with http:// or https://")
        _check_url(v)
        return v


class WebhookSubscriptionOut(BaseModel):
    id: int
    project_id: str
    name: str
    endpoint_url: str
    event_types: str
    has_secret: bool
    is_active: bool
    created_at: datetime

    class Config:
        from_attributes = True


class WebhookSubscriptionCreated(WebhookSubscriptionOut):
    secret: str | None


def _sub_out(sub: WebhookSubscription, model=WebhookSubscriptionOut):
    d = {k: getattr(sub, k) for k in ("id", "project_id", "name", "endpoint_url", "event_types", "is_active", "created_at")}
    d["has_secret"] = bool(sub.secret)
    if model is WebhookSubscriptionCreated:
        d["secret"] = sub.secret
    return model(**d)


class DeliveryPatch(BaseModel):
    status: str | None = None
    response_code: int | None = None
    attempts: int | None = None
    next_retry_at: datetime | None = None
    last_error: str | None = None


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
        try:
            return json.loads(v) if isinstance(v, str) else v
        except ValueError:   # text of a user event of 1.0
            return v


class WebhookDeliveryOut(BaseModel):
    id: int
    subscription_id: int
    event_id: int
    status: str
    response_code: int | None
    attempts: int
    attempt_count: int
    event_type: str
    payload: str | None
    next_retry_at: datetime | None
    last_error: str | None
    created_at: datetime

    class Config:
        from_attributes = True


# ── API Endpoints ─────────────────────────────────────────────────────────────

def _gate(action: str, authenticate=None):
    return Annotated[dict, Depends(policy.require(action, authenticate))]


Emitter = _gate("event:log:emit")
AdminOrInternal = Annotated[dict, Depends(require_admin_or_internal)]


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
    if bad := [n for n in names if not re.fullmatch(r"[A-Za-z0-9_.:-]*\*?", n)]:
        raise HTTPException(status_code=422, detail=f"event_type '{bad[0]}': a name, or the start of one followed by *")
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


def _own_sub(user: dict, db: Session, sub_id: int) -> WebhookSubscription:
    sub = db.get(WebhookSubscription, sub_id)
    if not sub or (not owns(user, sub.project_id)):
        raise HTTPException(status_code=404, detail="Subscription not found")
    return sub


@app.post("/events/subscriptions", response_model=WebhookSubscriptionCreated, status_code=status.HTTP_201_CREATED)
def create_subscription(user: _gate("event:subscription:create"), data: WebhookSubscriptionIn, db: DB):
    pid = user.get("project_id")
    if not pid:
        raise HTTPException(status_code=400, detail="token has no project_id")
    event_types_str = ",".join(data.event_types)
    sub = WebhookSubscription(
        project_id=pid,
        name=data.name,
        endpoint_url=data.endpoint_url,
        event_types=event_types_str,
        secret=data.secret,
        is_active=data.is_active,
    )
    db.add(sub)
    db.commit()
    db.refresh(sub)
    return _sub_out(sub, WebhookSubscriptionCreated)


@app.get("/events/subscriptions", response_model=list[WebhookSubscriptionOut])
def list_subscriptions(user: _gate("event:subscription:list"), db: DB, project_id: str | None = None,
                       limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0)):
    pid = project_id if _is_admin(user) and project_id else user.get("project_id")
    q = select(WebhookSubscription).where(WebhookSubscription.project_id == pid)
    q = q.order_by(WebhookSubscription.id).limit(limit).offset(offset)
    return [_sub_out(s) for s in db.execute(q).scalars().all()]


@app.get("/events/subscriptions/{sub_id}", response_model=WebhookSubscriptionOut)
def get_subscription(user: _gate("event:subscription:show"), sub_id: int, db: DB):
    return _sub_out(_own_sub(user, db, sub_id))


@app.get("/events/internal/subscriptions/{sub_id}", response_model=WebhookSubscriptionCreated)
def internal_get_subscription(user: AdminOrInternal, sub_id: int, db: DB):
    return _sub_out(_own_sub(user, db, sub_id), WebhookSubscriptionCreated)


@app.delete("/events/subscriptions/{sub_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_subscription(user: _gate("event:subscription:delete"), sub_id: int, db: DB):
    db.delete(_own_sub(user, db, sub_id))
    db.commit()
    return None


def _own_delivery(user: dict, db: Session, delivery_id: int) -> WebhookDelivery:
    d = db.get(WebhookDelivery, delivery_id)
    if not d or (not owns(user, d.subscription.project_id)):
        raise HTTPException(status_code=404, detail="Delivery not found")
    return d


@app.get("/events/deliveries", response_model=list[WebhookDeliveryOut])
def list_deliveries(user: _gate("event:delivery:list", require_user_or_internal), db: DB, subscription_id: int | None = None, status: str | None = None,
                    limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0)):
    q = select(WebhookDelivery)
    if (ids := visible_projects(user)) is not None:
        q = q.join(WebhookSubscription, WebhookDelivery.subscription_id == WebhookSubscription.id).where(
            WebhookSubscription.project_id.in_(ids))
    if subscription_id:
        q = q.where(WebhookDelivery.subscription_id == subscription_id)
    if status:
        q = q.where(WebhookDelivery.status == status)
        if status == "pending":
            q = q.where(or_(WebhookDelivery.next_retry_at.is_(None),
                            WebhookDelivery.next_retry_at <= datetime.now(timezone.utc)))
    q = q.order_by(WebhookDelivery.created_at.desc(), WebhookDelivery.id.desc()).limit(limit).offset(offset)
    return db.execute(q).scalars().unique().all()


@app.patch("/events/deliveries/{delivery_id}", response_model=WebhookDeliveryOut)
def patch_delivery(user: AdminOrInternal, delivery_id: int, data: DeliveryPatch, db: DB):
    d = _own_delivery(user, db, delivery_id)
    if data.status is not None and data.status not in ("pending", "success", "failed"):
        raise HTTPException(status_code=422, detail="status must be pending, success or failed")
    for k in data.model_fields_set:
        setattr(d, k, getattr(data, k))
    db.commit()
    db.refresh(d)
    return d


@app.post("/events/deliveries/{delivery_id}/retry", response_model=WebhookDeliveryOut)
def retry_delivery(user: _gate("event:delivery:retry"), delivery_id: int, db: DB):
    d = _own_delivery(user, db, delivery_id)
    d.status = "pending"
    d.attempts = 0
    d.next_retry_at = None
    db.commit()
    db.refresh(d)
    return d


try:
    from shared.metrics import setup_metrics
    setup_metrics(app, "event-api")
except Exception:  # best-effort: /metrics is optional, the API must still start
    pass

@app.get("/health")
def health_check():
    return {"status": "ok", "service": "event-api"}
