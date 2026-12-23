"""Tables of messaging-api."""
import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import JSON, BigInteger, DateTime, ForeignKey, Integer, String, UniqueConstraint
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
    origin: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)   # in a dead-letter queue: where it was before
    created_at: Mapped[datetime] = mapped_column(DateTime, default=now)
