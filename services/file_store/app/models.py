import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


def new_id() -> str:
    return str(uuid.uuid4())


class Node(Base):
    """A node with a file-store-worker, as it says itself (nodes.py)."""
    __tablename__ = "fs_nodes"
    host: Mapped[str] = mapped_column(String, primary_key=True)
    chassis: Mapped[str | None] = mapped_column(String, nullable=True)  # what OVN calls it
    room: Mapped[str] = mapped_column(Text, default="{}")  # {type: free GB}, for each type it can hold now
    protocols: Mapped[str] = mapped_column(String, default="nfs", server_default="nfs")  # what it can speak: "nfs" or "nfs,smb"
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)  # False: nothing new comes here
    last_seen: Mapped[datetime] = mapped_column(DateTime)
    up_since: Mapped[datetime] = mapped_column(DateTime)  # heard without a break from then to last_seen


class ShareNetwork(Base):
    __tablename__ = "fs_share_networks"
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String)
    project_id: Mapped[str] = mapped_column(String, index=True)
    network_id: Mapped[str] = mapped_column(String)
    subnet_id: Mapped[str | None] = mapped_column(String, nullable=True)
    port_id: Mapped[str | None] = mapped_column(String, nullable=True)
    port_name: Mapped[str | None] = mapped_column(String, nullable=True)
    ip: Mapped[str | None] = mapped_column(String, nullable=True)
    mac: Mapped[str | None] = mapped_column(String, nullable=True)
    prefix: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gateway: Mapped[str | None] = mapped_column(String, nullable=True)
    switch: Mapped[str | None] = mapped_column(String, nullable=True)
    share_type: Mapped[str] = mapped_column(String, default="lvm", server_default="lvm")  # lvm | ceph
    protocol: Mapped[str] = mapped_column(String, default="nfs", server_default="nfs")  # nfs | smb
    smb_hash: Mapped[str | None] = mapped_column(String, nullable=True)  # of its password (shared.nt_hash); good for signing in, so it is never shown
    host: Mapped[str] = mapped_column(String)
    move_to: Mapped[str | None] = mapped_column(String, nullable=True)  # the node that gets it once `host` has let go of it
    move_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # when that was asked
    chassis: Mapped[str | None] = mapped_column(String, nullable=True)  # the only one that has its address, as networking-api has it (peers.sync_port)
    status: Mapped[str] = mapped_column(String, default="creating")  # creating | active | moving | deleting | error
    status_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    ingress: Mapped[str | None] = mapped_column(Text, nullable=True)  # the addresses its security group lets in, as networking-api has them (peers.sync_port)
    last_export_id: Mapped[int] = mapped_column(Integer, default=0, server_default="0")  # the highest one ever given to a share here
    ready_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # first time it was usable; the reaper never deletes these
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class Share(Base):
    __tablename__ = "fs_shares"
    __table_args__ = (UniqueConstraint("project_id", "name"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String)
    project_id: Mapped[str] = mapped_column(String, index=True)
    share_network_id: Mapped[str] = mapped_column(ForeignKey("fs_share_networks.id"), index=True)
    size_gb: Mapped[int] = mapped_column(Integer)
    export_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # NFS clients know a mounted share by it: never changed, never given to another
    status: Mapped[str] = mapped_column(String, default="creating")  # creating | available | extending | shrinking | reverting | deleting | error
    status_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)  # why it is in error, or why the last change was not made
    snapshot_id: Mapped[str | None] = mapped_column(String, nullable=True)  # made from the files of this snapshot
    revert_to: Mapped[str | None] = mapped_column(String, nullable=True)  # the snapshot of the last revert
    task: Mapped[str | None] = mapped_column(String, nullable=True)  # that revert: the worker marks the disk with it, so that it is done once
    used_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    ready_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # first time it was usable; the reaper never deletes these
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class Snapshot(Base):
    __tablename__ = "fs_snapshots"
    __table_args__ = (UniqueConstraint("project_id", "name"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String)
    project_id: Mapped[str] = mapped_column(String, index=True)
    share_id: Mapped[str] = mapped_column(ForeignKey("fs_shares.id"), index=True)
    size_gb: Mapped[int] = mapped_column(Integer)  # of the share when it was made
    status: Mapped[str] = mapped_column(String, default="creating")  # creating | available | deleting | error
    status_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class AccessRule(Base):
    __tablename__ = "fs_access_rules"
    __table_args__ = (UniqueConstraint("share_id", "to_cidr"),)
    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    share_id: Mapped[str] = mapped_column(ForeignKey("fs_shares.id"), index=True)
    to_cidr: Mapped[str] = mapped_column(String)
    level: Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
