"""What ha-api keeps: the hosts it hears, the servers it protects, the reports about a host, and the servers it moved."""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, false
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def new_id() -> str:
    return str(uuid.uuid4())


class Segment(Base):
    """Hosts that stand in for each other, for example those of a rack."""
    __tablename__ = "ha_segments"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String, unique=True)
    description: Mapped[str | None] = mapped_column(String, nullable=True)
    recovery_method: Mapped[str] = mapped_column(String, default="auto")   # segments.METHODS
    max_down_percent: Mapped[int] = mapped_column(Integer, default=50, server_default="50")   # with more hosts silent nothing is recovered
    protect_all: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Host(Base):
    __tablename__ = "ha_hosts"
    host: Mapped[str] = mapped_column(String, primary_key=True)
    initiator_iqn: Mapped[str | None] = mapped_column(String, nullable=True)
    address: Mapped[str | None] = mapped_column(String, nullable=True)  # the node's IPv4 as the NFS server sees it
    nfs_blocked: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())  # fenced at the NFS server: its block is kept in place until `ha reset`
    last_seen: Mapped[datetime] = mapped_column(DateTime)
    state: Mapped[str] = mapped_column(String, default="up")  # up | suspect | recovering | down (nothing of it was cut off) | fenced
    fails: Mapped[int] = mapped_column(Integer, default=0)   # failed attempts to cut a disk off in this outage
    suspect_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    watchdog_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    watchdog_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reported: Mapped[str | None] = mapped_column(String, nullable=True)   # what does not work, in the last word of its watchdog
    faults: Mapped[str | None] = mapped_column(String, nullable=True)     # the same with a silent worker, as the monitor sees it
    closed: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())   # disabled in compute by the monitor for that
    segment_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    reserved: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())   # kept empty for a recovery of its segment
    maintenance: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())   # not recovered, and takes no recovered servers
    held: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())   # silent, but not recovered: too many of its segment are


def alive_at(h: Host) -> datetime:
    """When anything of the host was heard: its compute-worker or its watchdog."""
    return max(h.last_seen, h.watchdog_at) if h.watchdog_at else h.last_seen


class Protected(Base):
    __tablename__ = "ha_protected"
    server_id: Mapped[str] = mapped_column(String, primary_key=True)
    project_id: Mapped[str] = mapped_column(String, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Notification(Base):
    """Somebody says that a host is down: the monitor of ha-api, or an admin or a tool of theirs."""
    __tablename__ = "ha_notifications"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    host: Mapped[str] = mapped_column(String, index=True)
    source: Mapped[str] = mapped_column(String)
    payload: Mapped[str | None] = mapped_column(String, nullable=True)   # what the source had to say
    status: Mapped[str] = mapped_column(String)   # running | finished | failed | ignored
    message: Mapped[str | None] = mapped_column(String, nullable=True)
    prepared: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())   # the host is forced down and its servers are listed
    reserves: Mapped[str | None] = mapped_column(String, nullable=True)   # the reserved hosts that were taken for it, with commas
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Recovery(Base):
    """One server of a host that is down."""
    __tablename__ = "ha_recoveries"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    notification_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    host: Mapped[str] = mapped_column(String)
    server_id: Mapped[str | None] = mapped_column(String, nullable=True)
    project_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    status: Mapped[str] = mapped_column(String)  # pending | running | done | failed | skipped
    message: Mapped[str | None] = mapped_column(String, nullable=True)
    want: Mapped[str] = mapped_column(String, default="ACTIVE", server_default="ACTIVE")   # the status it has when it is done
    cut: Mapped[str | None] = mapped_column(String, nullable=True)   # its disks are cut off from the host: all | part
    note: Mapped[str | None] = mapped_column(String, nullable=True)   # what the operator should know about the cut
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    refused: Mapped[int] = mapped_column(Integer, default=0, server_default="0")   # those in which no host took it
    since: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)    # the first attempt; they end half an hour later
    next_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    moved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
