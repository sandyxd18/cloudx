from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


MAX_SERVERS_PER_REQUEST = 20
MAX_TRUSTED_CERTIFICATES = 50   # as in Nova   # they are made one after another within the request: ports, root volumes, host claims


class NicIn(BaseModel):
    network: str | None = None
    port: str | None = None

    @model_validator(mode="after")
    def _one(self):
        if bool(self.network) == bool(self.port):
            raise ValueError("an interface is a network or a port")
        return self


class ServerIn(BaseModel):
    name: str
    image: str | None = None
    boot_volume: str | None = None
    flavor: str
    # the interfaces: `network`, then each of `networks`, which is a network or a port that is there already, {"port": id or name}
    network: str | None = None
    networks: list[str | NicIn] = Field(default_factory=list, max_length=64)
    key_name: str | None = None
    keypair: str | None = None          # frontend alias for key_name
    public_key: str | None = Field(default=None, max_length=16384)   # the key itself, for who has no key pair here (a scaling group); key_name is then only its label
    backend: str | None = None
    user_data: str | None = None
    security_groups: list[str] = Field(default_factory=list)
    server_group: str | None = None   # server group id or name
    apart_from: list[str] = Field(default_factory=list, max_length=1000)   # ids of servers: on another node than theirs while one has room
    lease_id: str | None = None       # reservation lease, id or name: the server takes one of its places
    availability_zone: str | None = None
    volume_size: int | None = None    # root volume size override (GB)
    volume_type: str | None = None    # root volume type override (gp2, gp3, io1, sc1)
    encrypted_root: bool = False      # LUKS-encrypt the root volume made from the image (key in key-manager)
    ipv6: bool = False                # also allocate an IPv6 address on every network (refused if one has no IPv6 subnet)
    # Several servers, named name-1 .. name-N: max_count if they fit, at least min_count or none. max_count is min_count if left out.
    # key-manager certificates the image's signer must chain to (as Nova); none: default_trusted_certificate_ids
    trusted_image_certificates: list[str] | None = Field(default=None, max_length=MAX_TRUSTED_CERTIFICATES)
    min_count: int = Field(default=1, ge=1, le=MAX_SERVERS_PER_REQUEST)
    max_count: int | None = Field(default=None, ge=1, le=MAX_SERVERS_PER_REQUEST)

    @model_validator(mode="after")
    def _key(self):
        if self.public_key is not None:
            self.public_key = self.public_key.strip()
            if len(self.public_key.split()) < 2 or not self.public_key.isprintable():
                raise ValueError("public_key must be one line in OpenSSH authorized_keys format")
            if not (self.key_name or self.keypair):
                raise ValueError("public_key needs a key_name")
        return self

    @property
    def nics(self) -> list[tuple[str, str]]:
        """("network" or "port", reference) of every interface, each once."""
        given = [n if isinstance(n, NicIn) else NicIn(network=n) for n in [self.network, *self.networks] if n]
        return list(dict.fromkeys(("port", n.port) if n.port else ("network", n.network) for n in given))

    @model_validator(mode="after")
    def _interfaces(self):
        if not self.nics:
            raise ValueError("a server needs a network or a port")
        if (self.max_count or self.min_count) > 1 and any(kind == "port" for kind, _ in self.nics):
            raise ValueError("a port is for one server; create several servers from networks")
        return self

    @model_validator(mode="after")
    def _counts(self):
        if self.max_count is None:
            self.max_count = self.min_count
        if self.max_count < self.min_count:
            raise ValueError("max_count must be at least min_count")
        return self


class ServerResizeIn(BaseModel):
    flavor: str


class ServerRebuildIn(BaseModel):
    image: str
    trusted_image_certificates: list[str] | None = Field(default=None, max_length=MAX_TRUSTED_CERTIFICATES)   # left out: keep the server's; null or []: the default


class ServerRescueIn(BaseModel):
    image: str | None = None


class ServerPasswordIn(BaseModel):
    password: str


class ServerRebootIn(BaseModel):
    type: str = "soft"  # soft | hard


class ServerStopIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    force: bool = False     # the power is cut: the guest is not asked to shut down


class ServerGroupIn(BaseModel):
    name: str
    policy: Literal["anti-affinity", "affinity", "soft-anti-affinity", "soft-affinity"] = "anti-affinity"


class ServerUserDataIn(BaseModel):
    user_data: str


class FlavorIn(BaseModel):
    name: str
    vcpus: int = Field(gt=0)
    ram_mb: int = Field(gt=0)
    disk_gb: int = Field(gt=0)
    ephemeral_gb: int = Field(default=0, ge=0)
    swap_mb: int = Field(default=0, ge=0)
    is_public: bool = True
    extra_specs: dict[str, str] = Field(default_factory=dict)


class ServiceUpdateIn(BaseModel):
    disabled: bool | None = None
    disabled_reason: str | None = None
    forced_down: bool | None = None


class MoveIn(BaseModel):
    host: str | None = None
    hosts: list[str] | None = None   # evacuate: any of these nodes (ha-api: those of the segment)
    move_volumes: bool = False   # migrate of a SHUTOFF server: its LVM volumes on its node go to `host` too


class KeypairIn(BaseModel):
    name: str
    key_type: str = "rsa"  # rsa | ed25519
    user_id: str | None = None      # an admin (or a domain admin, inside its domain) makes it for this user
    project_id: str | None = None   # with user_id: the project it is made in (a domain admin must give one of its domain)


class KeypairImportIn(BaseModel):
    name: str
    public_key: str
    user_id: str | None = None
    project_id: str | None = None


class VolumeAttachIn(BaseModel):
    volume_id: str
    volume_name: str | None = None
    path: str
    host: str | None = None  # storage node that owns the LV; the compute-worker logs in over iSCSI if it is not itself
    target_dev: str | None = None
    max_iops: int | None = None  # limits of the volume's type, applied to the disk as libvirt <iotune>
    max_throughput: int | None = None  # MB/s
    encryption_key_id: str | None = None  # key-manager secret of an encrypted volume; only the id, never the passphrase


class ServerSnapshotIn(BaseModel):
    name: str


class ServerPortIn(BaseModel):
    port: str
    keep: bool = True   # false: the port goes with the server


class AggregateIn(BaseModel):
    name: str
    availability_zone: str | None = None


class AggregateUpdateIn(BaseModel):
    name: str | None = None
    availability_zone: str | None = None


class AggregateMetadataIn(BaseModel):
    metadata: dict[str, str | None]  # null value removes the key


class AggregateActionIn(BaseModel):
    """Payload for add_host / remove_host actions."""
    host: str
