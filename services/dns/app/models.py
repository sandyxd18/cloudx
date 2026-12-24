import uuid
from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def new_id() -> str:
    return str(uuid.uuid4())


class Zone(Base):
    __tablename__ = "dns_zones"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String, unique=True, index=True)
    project_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    kind: Mapped[str] = mapped_column(String, default="user")  # user | platform
    scope: Mapped[str] = mapped_column(String, default="public")  # public | internal
    email: Mapped[str] = mapped_column(String, default="")
    description: Mapped[str | None] = mapped_column(String, nullable=True)
    ttl: Mapped[int] = mapped_column(Integer, default=300)
    serial: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String, default="PENDING")   # what the workers said last, see routers/internal.py
    error: Mapped[str | None] = mapped_column(String, nullable=True)
    # Whose name it is, see names.proof_of: delegated | txt | admin | legacy (from before there was a check), None when nobody knows.
    proof: Mapped[str | None] = mapped_column(String, nullable=True)
    proof_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    proof_failed_since: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class RecordSet(Base):
    __tablename__ = "dns_recordsets"
    __table_args__ = (UniqueConstraint("zone_id", "name", "type"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    zone_id: Mapped[str] = mapped_column(ForeignKey("dns_zones.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    name: Mapped[str] = mapped_column(String)
    type: Mapped[str] = mapped_column(String)
    ttl: Mapped[int | None] = mapped_column(Integer, nullable=True)
    records: Mapped[list] = mapped_column(JSON)
    description: Mapped[str | None] = mapped_column(String, nullable=True)
    managed_by: Mapped[str | None] = mapped_column(String, nullable=True, index=True)  # "<resource_type>:<id>"


class Secondary(Base):
    __tablename__ = "dns_secondaries"
    __table_args__ = (UniqueConstraint("zone_id", "address"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    zone_id: Mapped[str] = mapped_column(ForeignKey("dns_zones.id", ondelete="CASCADE"), index=True)
    address: Mapped[str] = mapped_column(String)


class Node(Base):
    """A host whose dns-worker reports."""
    __tablename__ = "dns_nodes"
    host: Mapped[str] = mapped_column(String, primary_key=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime)


class Served(Base):
    """Which version of a zone the name servers of a host answer with, and why not the last one."""
    __tablename__ = "dns_served"
    zone_id: Mapped[str] = mapped_column(ForeignKey("dns_zones.id", ondelete="CASCADE"), primary_key=True)
    host: Mapped[str] = mapped_column(String, primary_key=True)
    serial: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String, nullable=True)


class Transfer(Base):
    """A zone that its project offers to another one."""
    __tablename__ = "dns_transfers"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    zone_id: Mapped[str] = mapped_column(ForeignKey("dns_zones.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    target_project_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)   # None: whoever has the key
    key_hash: Mapped[str] = mapped_column(String)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Blacklist(Base):
    """Names of zones that only an admin can make; * stands for any text."""
    __tablename__ = "dns_blacklists"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    pattern: Mapped[str] = mapped_column(String, unique=True)
    description: Mapped[str | None] = mapped_column(String, nullable=True)
