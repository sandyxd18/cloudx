from pydantic import BaseModel, Field

# ── Pydantic schemas ───────────────────────────────────────────────────────────

class VolumeIn(BaseModel):
    name:          str
    size_gb:       int | None = Field(None, gt=0)
    size:          int | None = None
    image:         str | None = None
    image_id:      str | None = None
    snapshot:      str | None = None
    source_volume: str | None = None
    bootable:      bool = False
    volume_type:   str | None = None
    multiattach:   bool = False
    encrypted:     bool = False
    group:         str | None = None   # a volume group (id or name) the new volume goes into


class VolumeInternalIn(BaseModel):
    name:             str
    size_gb:          int = Field(gt=0)
    image_id:         str | None = None
    image_ref:        str | None = None
    snapshot_id:      str | None = None
    source_volume_id: str | None = None
    bootable:         bool = False
    source_type:      str | None = None
    volume_type:      str | None = None
    project_id:       str | None = None
    encrypted:        bool = False
    image_encryption_key_id: str | None = None   # the image is a LUKS container (`cinder_encryption_key_id` of the image)
    trusted_image_certificates: list[str] = Field(default_factory=list, max_length=50)   # of the server, checked by the worker


class AttachIn(BaseModel):
    server: str = ""
    server_id: str | None = None

    def model_post_init(self, __context):
        if not self.server and self.server_id:
            self.server = self.server_id


class SnapshotIn(BaseModel):
    name: str


class ImageUploadIn(BaseModel):
    image_name: str
    project_id: str | None = None   # owner of the image; the volume's project when left out
    visibility: str = "private"


class SnapshotScheduleIn(BaseModel):
    interval_seconds: int = Field(default=3600, ge=60)
    retention_count: int = Field(default=5, ge=1)


class InternalAttachIn(BaseModel):
    server_id:     str
    target_device: str | None = None


class VolumeTypeIn(BaseModel):
    name:           str
    description:    str | None = None
    backend:        str = "lvm"
    disk_type:      str = "sata_ssd"
    max_iops:       int | None = None
    max_throughput: int | None = None
    is_public:      bool = True
    lvm_type:       str = "default"   # default | thin


class VolumeTypeUpdateIn(BaseModel):
    """Mutable fields only: backend, disk_type and lvm_type decide where volumes live, so they are not editable."""
    model_config = {"extra": "forbid"}

    description:    str | None = None
    max_iops:       int | None = Field(None, ge=0)
    max_throughput: int | None = Field(None, ge=0)
    is_public:      bool = True


class GroupTypeIn(BaseModel):
    model_config = {"extra": "forbid"}

    name:        str
    description: str | None = None
    specs:       dict = {}   # known: consistent_snapshot (true/false)


class GroupTypeUpdateIn(BaseModel):
    model_config = {"extra": "forbid"}

    name:        str | None = None
    description: str | None = None
    specs:       dict | None = None   # replaces all of them


class GroupIn(BaseModel):
    model_config = {"extra": "forbid"}

    name:           str
    description:    str | None = None
    group_type:     str | None = None   # id or name; "default" when not given
    volume_types:   list[str] = []      # ids or names of the volume types its members may have
    volumes:        list[str] = []      # volumes (ids or names) that go into it now
    group_snapshot: str | None = None   # make it from a group snapshot: a new volume per member snapshot
    source_group:   str | None = None   # make it from another group: a clone of each of its volumes


class GroupUpdateIn(BaseModel):
    model_config = {"extra": "forbid"}

    name:        str | None = None
    description: str | None = None


class GroupSnapshotIn(BaseModel):
    model_config = {"extra": "forbid"}

    name:        str
    description: str | None = None
    group:       str


class ConsistencyGroupIn(BaseModel):
    name:        str
    description: str | None = None
    volume_ids:  list[str] = []


class CGSnapshotIn(BaseModel):
    name:                 str
    description:          str | None = None
    consistency_group_id: str


# ── Backup ─────────────────────────────────────────────────────────────────────

class BackupIn(BaseModel):
    name: str | None = None


class RestoreIn(BaseModel):
    name: str | None = None            # name for the restored volume
    volume_type: str | None = None


# ── Volume Quotas ─────────────────────────────────────────────────────────────

class QuotaIn(BaseModel):
    volumes:   int | None = None
    gigabytes: int | None = None
    snapshots: int | None = None
    groups:    int | None = None


# ── Volume Migration ─────────────────────────────────────────────────────────
# Allows an operator to migrate a volume to a different backend/host.
# The volume must be in 'available' state (not attached) for a cold migration,
# or in 'in-use' state with live_migration=True for live migration.
# Reference: Block storage volume migration specification

class RetypedIn(BaseModel):
    """What block-store's worker reports when the copy of a retype that changes the encryption is over."""
    ok: bool
    new_type: str
    path: str | None = None          # the volume under its usual name, now with the new encryption
    error: str | None = None
    intact: bool = True              # False: the old volume may be gone too (the volume is then `error`)
    old_key_id: str | None = None
    new_key_id: str | None = None


class VolumeMigrateIn(BaseModel):
    host: str                        # target host (e.g. "block_store@lvm#lvm")
    force_host_copy: bool = False    # force copy even if driver-assisted migration is possible
    lock_volume: bool = False        # lock during migration (prevents use while migrating)


# ── Volume Replication & DR (Phase 7.3) ──────────────────────────────────────

class ReplicationEnableIn(BaseModel):
    target: str | None = None              # the storage node of an LVM replica
    target_type: str | None = None         # the volume type of the replica; the volume's own type when left out
    interval: int | None = Field(None, ge=5, le=525600)   # minutes between scheduled syncs; none = sync by hand
    mode: str = "async"


class ReplicationSetIn(BaseModel):
    interval: int | None = Field(None, ge=5, le=525600)


class ReplicationSyncIn(BaseModel):
    full: bool = False                     # send every chunk, not only those that differ
