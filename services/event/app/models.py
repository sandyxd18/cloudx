"""The tables of event-api."""
import json
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, false
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def now() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return uuid.uuid4().hex


def value_of(payload: str | None) -> Any:
    try:
        return None if payload is None else json.loads(payload)
    except ValueError:   # text of a user event of 1.0
        return payload


class Base(DeclarativeBase):
    pass


class WebhookSubscription(Base):
    __tablename__ = "event_webhook_subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)   # "" for an admin without a project
    all_projects: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())   # of the whole cloud, for system admins
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    endpoint_url: Mapped[str] = mapped_column(String(512), nullable=False)
    event_types: Mapped[str] = mapped_column(Text, nullable=False)   # names, or starts of names followed by *, separated by commas
    secret: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)

    @property
    def types(self) -> list[str]:
        return [t.strip() for t in self.event_types.split(",") if t.strip()]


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
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, index=True)


class WebhookDelivery(Base):
    __tablename__ = "event_webhook_deliveries"
    __table_args__ = (Index("ix_event_webhook_deliveries_due", "subscription_id", "status", "next_retry_at"),
                      Index("ix_event_webhook_deliveries_status", "status", "next_retry_at"),
                      Index("ix_event_webhook_deliveries_event_id", "event_id"), Index("ix_event_webhook_deliveries_created_at", "created_at"))

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    subscription_id: Mapped[int] = mapped_column(Integer, ForeignKey("event_webhook_subscriptions.id"), nullable=False)
    event_id: Mapped[int] = mapped_column(Integer, ForeignKey("event_logs.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending, success, failed
    response_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)   # with a holder: until when it is his; none: now
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    holder: Mapped[str | None] = mapped_column(String(36), nullable=True)   # the sender that has it
