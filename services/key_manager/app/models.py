"""Tables of key-manager-api."""
import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Secret(Base):
    __tablename__ = "key_manager_secrets"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: f"sec-{uuid.uuid4().hex[:12]}")
    name: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    secret_type: Mapped[str] = mapped_column(String(32), default="symmetric")  # symmetric, passphrase, certificate, rsa, opaque
    encrypted_payload: Mapped[str | None] = mapped_column(Text, nullable=True)   # empty until a deferred secret gets its payload
    algorithm: Mapped[str | None] = mapped_column(String(32), nullable=True)
    bit_length: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    creator_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    expiration: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payload_content_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payload_content_encoding: Mapped[str | None] = mapped_column(String(16), nullable=True)   # None or "base64"
    meta_json: Mapped[str | None] = mapped_column(Text, nullable=True)   # {"key": "value"} set by the user
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class SecretContainer(Base):
    __tablename__ = "key_manager_containers"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: f"ctr-{uuid.uuid4().hex[:12]}")
    name: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    container_type: Mapped[str] = mapped_column(String(32), default="generic")  # generic, rsa, certificate
    secret_refs_json: Mapped[str] = mapped_column(Text, default="[]")
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    creator_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class Order(Base):
    __tablename__ = "key_manager_orders"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: f"ord-{uuid.uuid4().hex[:12]}")
    order_type: Mapped[str] = mapped_column(String(32), nullable=False)   # key, asymmetric
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")   # orders finish before the answer, so there is no PENDING
    meta_json: Mapped[str] = mapped_column(Text, default="{}")
    secret_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    container_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    creator_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
