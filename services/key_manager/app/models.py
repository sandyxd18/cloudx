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
    encrypted_payload: Mapped[str] = mapped_column(Text, nullable=False)
    algorithm: Mapped[str | None] = mapped_column(String(32), nullable=True)
    bit_length: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class SecretContainer(Base):
    __tablename__ = "key_manager_containers"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: f"ctr-{uuid.uuid4().hex[:12]}")
    name: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    container_type: Mapped[str] = mapped_column(String(32), default="generic")  # generic, rsa, certificate
    secret_refs_json: Mapped[str] = mapped_column(Text, default="[]")
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
