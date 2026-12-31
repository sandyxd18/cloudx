import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, validates


class Base(DeclarativeBase):
    pass


def new_id() -> str:
    return str(uuid.uuid4())


# ── ORM models ─────────────────────────────────────────────────────────────────

DISK_TYPES = ("sata_ssd", "sas_ssd", "nvme_ssd", "sata_hdd", "sas_hdd")


class VolumeType(Base):
    """Performance profile for volumes — analogous to AWS EBS volume types."""
    __tablename__ = "block_store_volume_types"
    id:             Mapped[str]      = mapped_column(String, primary_key=True, default=new_id)
    name:           Mapped[str]      = mapped_column(String, unique=True, index=True)
    backend:        Mapped[str]      = mapped_column(String, default="lvm")
    disk_type:      Mapped[str]      = mapped_column(String, default="sata_ssd")
    description:    Mapped[str|None] = mapped_column(String, nullable=True)
    max_iops:       Mapped[int|None] = mapped_column(Integer, nullable=True)
    max_throughput: Mapped[int|None] = mapped_column(Integer, nullable=True)
    is_public:      Mapped[bool]     = mapped_column(Boolean, default=True)
    lvm_type:       Mapped[str]      = mapped_column(String, default="default")  # default | thin
    created_at:     Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class Volume(Base):
    __tablename__ = "block_store_volumes"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_block_store_volumes_project_name"),)   # names are per project

    id:                    Mapped[str]      = mapped_column(String, primary_key=True, default=new_id)
    name:                  Mapped[str]      = mapped_column(String, index=True)
    size_gb:               Mapped[int]      = mapped_column(Integer)
    status:                Mapped[str]      = mapped_column(String, default="creating")
    attached_to_server_id: Mapped[str|None] = mapped_column(String, nullable=True)
    attached_to_container_id: Mapped[str|None] = mapped_column(String, nullable=True)
    used_by:               Mapped[str|None] = mapped_column(String, nullable=True)  # server | container: whoever had it first (containers.py); None: nobody yet
    filesystem:            Mapped[str|None] = mapped_column(String, nullable=True)  # what a node made on it for a container
    path:                  Mapped[str]      = mapped_column(String, default="")
    backend:               Mapped[str|None] = mapped_column(String, nullable=True, default="lvm")
    # Storage node that owns the LV (NULL = host-independent backend or a volume created before multi-node LVM)
    host:                  Mapped[str|None] = mapped_column(String, nullable=True)
    bootable:              Mapped[bool]     = mapped_column(Boolean, default=False)
    image_id:              Mapped[str|None] = mapped_column(String, nullable=True)
    snapshot_id:           Mapped[str|None] = mapped_column(String, nullable=True)
    source_volume_id:      Mapped[str|None] = mapped_column(String, nullable=True)
    backup_id:             Mapped[str|None] = mapped_column(String, nullable=True)  # restored from this backup, which may be gone by now
    source_type:           Mapped[str|None] = mapped_column(String, nullable=True)
    target_device:         Mapped[str|None] = mapped_column(String, nullable=True)
    project_id:            Mapped[str|None] = mapped_column(String, nullable=True, index=True)
    volume_type:           Mapped[str|None] = mapped_column(String, nullable=True)
    error_message:         Mapped[str|None] = mapped_column(String, nullable=True)
    multiattach:           Mapped[bool]     = mapped_column(Boolean, default=False)
    replication_status:    Mapped[str]      = mapped_column(String, default="disabled")
    replication_target:    Mapped[str|None] = mapped_column(String, nullable=True)
    replication_mode:      Mapped[str|None] = mapped_column(String, nullable=True, default="async")
    last_replicated_at:    Mapped[datetime|None] = mapped_column(DateTime, nullable=True)
    replication_target_type: Mapped[str|None] = mapped_column(String, nullable=True)   # volume type of the replica (its backend)
    replication_interval:  Mapped[int|None] = mapped_column(Integer, nullable=True)   # minutes between scheduled syncs
    replication_next_at:   Mapped[datetime|None] = mapped_column(DateTime, nullable=True)
    replication_started_at: Mapped[datetime|None] = mapped_column(DateTime, nullable=True)   # of the running or last sync
    last_replication_bytes: Mapped[int|None] = mapped_column(BigInteger, nullable=True)   # what the last good sync sent
    replication_error:     Mapped[str|None] = mapped_column(String, nullable=True)
    encryption_key_id:     Mapped[str|None] = mapped_column(String, nullable=True)  # key-manager secret; NULL = not encrypted
    group_id:              Mapped[str|None] = mapped_column(String, nullable=True, index=True)  # the volume group it is in (at most one)
    # a cold move (os-migrate_volume of a detached volume) was asked to stop; the copying worker reads it every few seconds
    migration_cancel_requested_at: Mapped[datetime|None] = mapped_column(DateTime, nullable=True)
    created_at:            Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    @classmethod
    def counted(cls):
        """What counts for a quota. Also a volume in error: it may have its place on the storage until it is deleted."""
        return cls.status != "deleting"

    @validates("attached_to_server_id")
    def _a_server_has_it(self, _, server_id):
        if server_id:
            self.used_by = "server"
        return server_id


class Snapshot(Base):
    __tablename__ = "block_store_snapshots"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_block_store_snapshots_project_name"),)   # names are per project

    id:         Mapped[str]      = mapped_column(String, primary_key=True, default=new_id)
    name:       Mapped[str]      = mapped_column(String, index=True)
    volume_id:  Mapped[str]      = mapped_column(String)
    project_id: Mapped[str|None] = mapped_column(String, nullable=True, index=True)  # its volume's, when it was taken
    size_gb:    Mapped[int]      = mapped_column(Integer)
    status:     Mapped[str]      = mapped_column(String, default="creating")
    path:       Mapped[str]      = mapped_column(String, default="")
    backend:    Mapped[str|None] = mapped_column(String, nullable=True, default="lvm")
    encryption_key_id: Mapped[str|None] = mapped_column(String, nullable=True)  # the key of the volume it was taken from
    schedule_id: Mapped[str|None] = mapped_column(String, nullable=True)  # the schedule that took it; None: somebody did
    host:        Mapped[str|None] = mapped_column(String, nullable=True)  # the volume moved away: the LVM node the snapshot stayed on
    kept_volume: Mapped[str|None] = mapped_column(String, nullable=True)  # and the name of the old volume it depends on
    group_snapshot_id: Mapped[str|None] = mapped_column(String, nullable=True, index=True)  # taken as part of this group snapshot
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class VolumeSnapshotSchedule(Base):
    """Scheduled auto-snapshots for volumes."""
    __tablename__ = "block_store_snapshot_schedules"
    id:               Mapped[str]           = mapped_column(String, primary_key=True, default=new_id)
    volume_id:        Mapped[str]           = mapped_column(String, ForeignKey("block_store_volumes.id"))
    interval_seconds: Mapped[int]           = mapped_column(Integer, default=3600)
    retention_count:  Mapped[int]           = mapped_column(Integer, default=5)
    last_run_at:      Mapped[datetime|None] = mapped_column(DateTime, nullable=True)
    created_at:       Mapped[datetime]      = mapped_column(DateTime, default=datetime.utcnow)


class VolumeQuota(Base):
    """Per-project volume quota limits."""
    __tablename__ = "block_store_volume_quotas"
    project_id:  Mapped[str]     = mapped_column(String, primary_key=True)
    volumes:     Mapped[int]     = mapped_column(Integer, default=10)     # max number of volumes
    gigabytes:   Mapped[int]     = mapped_column(Integer, default=1000)   # max total GB
    snapshots:   Mapped[int]     = mapped_column(Integer, default=10)     # max snapshots
    groups:      Mapped[int]     = mapped_column(Integer, default=10)     # max volume groups
    created_at:  Mapped[datetime]= mapped_column(DateTime, default=datetime.utcnow)


class GroupType(Base):
    """What a kind of volume group does; `specs` is a JSON object (known: consistent_snapshot). Admins make them."""
    __tablename__ = "block_store_group_types"
    id:          Mapped[str]      = mapped_column(String, primary_key=True, default=new_id)
    name:        Mapped[str]      = mapped_column(String, unique=True, index=True)   # unique in the whole cloud, like volume types
    description: Mapped[str|None] = mapped_column(String, nullable=True)
    specs:       Mapped[str]      = mapped_column(String, default="{}")
    created_at:  Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class VolumeGroup(Base):
    """A set of volumes of one project, of the volume types the group allows. Its members point at it (volumes.group_id)."""
    __tablename__ = "block_store_groups"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_block_store_groups_project_name"),)   # names are per project
    id:            Mapped[str]      = mapped_column(String, primary_key=True, default=new_id)
    name:          Mapped[str]      = mapped_column(String, index=True)
    description:   Mapped[str|None] = mapped_column(String, nullable=True)
    status:        Mapped[str]      = mapped_column(String, default="available")   # creating | available | error
    project_id:    Mapped[str|None] = mapped_column(String, nullable=True, index=True)
    group_type_id: Mapped[str]      = mapped_column(String, index=True)
    volume_types:  Mapped[str]      = mapped_column(String, default="[]")   # JSON list of volume type names
    error_message: Mapped[str|None] = mapped_column(String, nullable=True)
    created_at:    Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class VolumeBackup(Base):
    """Full-data volume backup stored as an object in MinIO/S3 (Swift-like)."""
    __tablename__ = "block_store_backups"
    id:            Mapped[str]      = mapped_column(String, primary_key=True, default=new_id)
    name:          Mapped[str]      = mapped_column(String, index=True)
    volume_id:     Mapped[str]      = mapped_column(String, index=True)
    size_gb:       Mapped[int]      = mapped_column(Integer)
    status:        Mapped[str]      = mapped_column(String, default="creating")  # creating|available|restoring|error
    backend:       Mapped[str|None] = mapped_column(String, nullable=True)
    object_key:    Mapped[str|None] = mapped_column(String, nullable=True)   # MinIO object path
    project_id:    Mapped[str|None] = mapped_column(String, nullable=True, index=True)
    error_message: Mapped[str|None] = mapped_column(String, nullable=True)
    encryption_key_id: Mapped[str|None] = mapped_column(String, nullable=True)  # the key of the volume it was taken from; the object holds the LUKS container as it is
    # of the volume, given to a restore; NULL for backups made before block_store_0011 (restored not bootable)
    bootable:      Mapped[bool|None] = mapped_column(Boolean, nullable=True)
    image_id:      Mapped[str|None] = mapped_column(String, nullable=True)
    used_by:       Mapped[str|None] = mapped_column(String, nullable=True)   # of the volume, like the filesystem
    filesystem:    Mapped[str|None] = mapped_column(String, nullable=True)
    created_at:    Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class GroupSnapshot(Base):
    """A snapshot of every volume of a group, taken together. Its member snapshots point at it (snapshots.group_snapshot_id)."""
    __tablename__ = "block_store_group_snapshots"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_block_store_group_snapshots_project_name"),)   # per project
    id:            Mapped[str]      = mapped_column(String, primary_key=True, default=new_id)
    name:          Mapped[str]      = mapped_column(String, index=True)
    description:   Mapped[str|None] = mapped_column(String, nullable=True)
    group_id:      Mapped[str]      = mapped_column(String, index=True)
    status:        Mapped[str]      = mapped_column(String, default="creating")   # creating | available | error | deleting
    project_id:    Mapped[str|None] = mapped_column(String, nullable=True, index=True)
    error_message: Mapped[str|None] = mapped_column(String, nullable=True)
    created_at:    Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)