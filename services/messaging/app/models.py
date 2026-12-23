"""Tables of messaging-api."""
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, BigInteger, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def new_id() -> str:
    return str(uuid.uuid4())


def now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Queue(Base):
    __tablename__ = "msg_queues"
    __table_args__ = (UniqueConstraint("project_id", "name"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(String, index=True)
    name: Mapped[str] = mapped_column(String)
    description: Mapped[str] = mapped_column(String, default="", server_default="")
    meta: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    default_ttl: Mapped[int] = mapped_column(Integer, default=3600, server_default="3600")
    default_delay: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    max_message_bytes: Mapped[int] = mapped_column(Integer, default=65536, server_default="65536")
    # both or none: after max_claims claims without an ack a message goes to that queue, which has none itself
    dead_letter_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    max_claims: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # what msg_messages holds of this queue, also expired messages the sweeper has not removed yet; changed with the row locked
    message_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    bytes: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Message(Base):
    __tablename__ = "msg_messages"
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)  # FIFO order
    queue_id: Mapped[str] = mapped_column(String, ForeignKey("msg_queues.id", ondelete="CASCADE"), index=True)
    body: Mapped[Any] = mapped_column(JSON)
    size: Mapped[int] = mapped_column(Integer, default=0, server_default="0")   # of the body as it is stored
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    visible_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)   # a delayed message
    claim_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deliveries: Mapped[int] = mapped_column(Integer, default=0)
    origin: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)   # the topic it came from, and in a dead-letter queue where it was before
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Topic(Base):
    """Holds no messages: each is copied to the subscriptions when it is published."""
    __tablename__ = "msg_topics"
    __table_args__ = (UniqueConstraint("project_id", "name"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(String, index=True)
    name: Mapped[str] = mapped_column(String)
    description: Mapped[str] = mapped_column(String, default="", server_default="")
    meta: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Subscription(Base):
    """Of a queue (queue_id) or of a webhook (url and secret), in the project of the topic."""
    __tablename__ = "msg_subscriptions"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    topic_id: Mapped[str] = mapped_column(String, ForeignKey("msg_topics.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[str] = mapped_column(String, index=True)
    queue_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    url: Mapped[str | None] = mapped_column(String, nullable=True)
    secret: Mapped[str | None] = mapped_column(String, nullable=True)
    dead_letter_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)   # the queue for what cannot be delivered
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # the pending deliveries, and the bytes of their bodies; changed with the row locked
    waiting: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    waiting_bytes: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)


class Delivery(Base):
    """A message on its way to a webhook; when it is delivered or failed, what came of it."""
    __tablename__ = "msg_deliveries"
    __table_args__ = (Index("ix_msg_deliveries_due", "subscription_id", "state", "next_try_at"),)
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    subscription_id: Mapped[str] = mapped_column(String, ForeignKey("msg_subscriptions.id", ondelete="CASCADE"))
    project_id: Mapped[str] = mapped_column(String)
    message_id: Mapped[str] = mapped_column(String)
    body: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=True)   # only while it is pending
    size: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String, default="pending")   # pending, delivered, failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_try_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    holder: Mapped[str | None] = mapped_column(String, nullable=True, index=True)   # who is sending it now, until next_try_at
    response_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    published_at: Mapped[datetime] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
