"""Tables of key-manager-api."""
import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Index, Integer, String, Text, UniqueConstraint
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


class Acl(Base):
    """Who may read a secret or a container besides the default (the whole project); no row = the default."""
    __tablename__ = "key_manager_acls"
    entity_type: Mapped[str] = mapped_column(String(16), primary_key=True)   # secret, container
    entity_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    operation: Mapped[str] = mapped_column(String(16), primary_key=True, default="read")
    project_access: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    users_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")   # user ids, any project
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class Consumer(Base):
    """A resource that uses a secret or a container (Barbican style): deleting the entity is refused while there is one."""
    __tablename__ = "key_manager_consumers"
    __table_args__ = (
        UniqueConstraint("entity_type", "entity_id", "service", "resource_type", "resource_id", name="uq_key_manager_consumer"),
        Index("ix_key_manager_consumers_entity", "entity_type", "entity_id"),
    )
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: f"csm-{uuid.uuid4().hex[:12]}")
    entity_type: Mapped[str] = mapped_column(String(16), nullable=False)
    entity_id: Mapped[str] = mapped_column(String(64), nullable=False)
    service: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(128), nullable=False)
    resource_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    creator_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
