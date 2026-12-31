import ipaddress
import re
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, AliasChoices, BaseModel, Field, field_validator, model_validator
from shared.dns_validate import LABEL, normalize_zone_name


def _dns_label(v: str | None) -> str | None:
    """A host name without dots, lower case; "" clears like null."""
    if not v:
        return None
    v = v.lower()
    if not LABEL.match(v):
        raise ValueError("dns_name must be one DNS label: letters, digits and hyphens, at most 63")
    return v


DnsLabel = Annotated[str | None, AfterValidator(_dns_label)]
DnsDomain = Annotated[str | None, AfterValidator(lambda v: normalize_zone_name(v) if v else None)]


class NetworkIn(BaseModel):
    name: str
    external: bool = False
    mtu: int | None = Field(default=None, ge=68, le=9216)
    dns_domain: DnsDomain = None   # ports with a dns_name are registered under it in a DNS zone of their project

class SubnetIn(BaseModel):
    name: str
    network: str
    cidr: str | None = None            # may be left out when subnetpool_id is given
    subnetpool_id: str | None = None   # id or name of a subnet pool the CIDR is taken from
    prefixlen: int | None = Field(default=None, ge=1, le=128)  # with subnetpool_id and no cidr
    gateway: str | None = None
    gateway_ip: str | None = None
    allocation_start: str | None = None
    allocation_end: str | None = None
    dns_nameservers: list[str] = Field(default_factory=list)
    enable_dhcp: bool = True
    ip_version: int = 4                # 4 | 6
    ipv6_ra_mode: str | None = None    # slaac | dhcpv6-stateful | dhcpv6-stateless
    ipv6_address_mode: str | None = None
    segment_id: str | None = None      # admin: bind the subnet to a flat or vlan segment of the network

class RouterIn(BaseModel):
    name: str

class Route(BaseModel):
    destination: str
    nexthop: str

    @field_validator("destination")
    @classmethod
    def _v_dest(cls, v):
        return str(ipaddress.ip_network(v, strict=False))

    @field_validator("nexthop")
    @classmethod
    def _v_hop(cls, v):
        return str(ipaddress.ip_address(v))

class RouterUpdate(BaseModel):
    routes: list[Route] | None = None
    qos_policy_id: str | None = None  # null detaches the policy; leaving the field out changes nothing

class NetworkUpdate(BaseModel):
    qos_policy_id: str | None = None  # null detaches the policy; leaving the field out changes nothing
    dns_domain: DnsDomain = None      # null clears it; leaving the field out changes nothing

class FloatingIPUpdate(BaseModel):
    qos_policy_id: str | None = None  # null detaches the policy; leaving the field out changes nothing
    ptr: Annotated[str, AfterValidator(normalize_zone_name)] | None = None  # null: the automatic name; leaving the field out changes nothing

class AddressPair(BaseModel):
    ip_address: str
    mac_address: str | None = Field(default=None, pattern=r"^([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")

    @field_validator("ip_address")
    @classmethod
    def _v_ip(cls, v):
        return str(ipaddress.ip_interface(v).network if "/" in v else ipaddress.ip_address(v))

class RouterInterfaceIn(BaseModel):
    subnet: str

class PortIn(BaseModel):
    name: str
    network: str
    ip_address: str | None = None
    fixed_ip: str | None = None
    fixed_ips: list[dict] = Field(default_factory=list)  # [{"subnet_id":..., "ip_address":...}] dual-stack
    device_id: str | None = None
    device_owner: str | None = None
    security_group_ids: list[str] = Field(default_factory=list)
    port_security_enabled: bool = True
    dns_name: DnsLabel = None      # known to the machines on the network, and in DNS when the network has a dns_domain
    qos_max_kbps: int | None = None
    qos_burst_kbps: int | None = None
    qos_policy_id: str | None = None  # id or name of a QoS policy the caller can see
    allowed_address_pairs: list[AddressPair] = Field(default_factory=list)
    host: str | None = None    # routed network: the compute host the port will be on, which picks the subnet

class PortUpdate(BaseModel):
    name: str | None = None
    dns_name: DnsLabel = None         # null clears it; leaving the field out changes nothing
    allowed_address_pairs: list[AddressPair] | None = None
    qos_max_kbps: int | None = None
    qos_burst_kbps: int | None = None
    qos_policy_id: str | None = None  # null detaches the policy; leaving the field out changes nothing

class TrunkIn(BaseModel):
    name: str
    description: str | None = None
    port_id: str                               # parent port UUID
    project_id: str | None = None

class TrunkSubPortIn(BaseModel):
    port_id: str
    segmentation_type: str = "vlan"            # vlan | vxlan
    segmentation_id: int                       # VLAN tag 1-4094

class TrunkSubPortsPayload(BaseModel):
    sub_ports: list[TrunkSubPortIn]

class FloatingIPIn(BaseModel):
    name: str | None = None
    network: str | None = None
    external_network: str | None = None
    floating_ip: str | None = Field(default=None, examples=["203.0.113.10"])
    fixed_port: str | None = None

class FloatingIPAssociateIn(BaseModel):
    port: str | None = None
    server: str | None = None
    router: str | None = None

class RouterGatewayIn(BaseModel):
    external_network: str | None = None
    # backward-compat: some callers send 'network' instead of 'external_network'
    network: str | None = None

    @property
    def resolved_network(self) -> str | None:
        return self.external_network or self.network

class SecurityGroupIn(BaseModel):
    name: str
    description: str | None = None
    project_id: str | None = None

class SecurityGroupRuleIn(BaseModel):
    direction: str
    ethertype: str = "IPv4"
    protocol: str = "any"
    # port_range_min/max are the Neutron-style names the CLI sends; without the alias they were dropped as unknown
    # fields and the rule opened every port of the protocol
    port_min: int | None = Field(default=None, validation_alias=AliasChoices("port_min", "port_range_min"))
    port_max: int | None = Field(default=None, validation_alias=AliasChoices("port_max", "port_range_max"))
    remote_ip_prefix: str | None = None
    remote_group_id: str | None = None
    action: str = "allow"

class PortSecurityGroupsIn(BaseModel):
    security_group_ids: list[str] = Field(default_factory=list)

# ═══════════════════════════════════════════════════════════════════════════════
# VPC Peering (Phase 6.3)
# ═══════════════════════════════════════════════════════════════════════════════

class VPCPeeringIn(BaseModel):
    name: str
    accepter_router_id: str

class VPCPeeringOut(BaseModel):
    id: str
    name: str
    project_id: str
    requester_router_id: str
    accepter_router_id: str
    requester_router_name: str
    accepter_router_name: str
    status: str
    transit_cidr: str | None = None
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True

# ═══════════════════════════════════════════════════════════════════════════════
# BGP Dynamic Gateway (Phase 6.3)
# ═══════════════════════════════════════════════════════════════════════════════

def _ip(v: str) -> str:
    return str(ipaddress.ip_address(v))

def _host(v: str) -> str:
    try:
        return _ip(v)
    except ValueError:
        if not re.fullmatch(r"(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]{0,62}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,62}[A-Za-z0-9])?)*", v):
            raise ValueError("invalid address")
        return v

def _nets(v):
    return v and [str(ipaddress.ip_network(c, strict=False)) for c in v]

class BGPPeerIn(BaseModel):
    # values end up in an FRR config snippet: keep them to a safe alphabet
    name: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    router_id: str
    peer_ip: str
    remote_as: int = Field(ge=1, le=4294967295)
    local_as: int = Field(ge=1, le=4294967295)
    auth_password: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.:!@%^*+=-]{1,80}$")
    advertised_prefixes: list[str] | None = None

    @field_validator("peer_ip")
    @classmethod
    def _v_ip(cls, v):
        return _ip(v)

    @field_validator("advertised_prefixes")
    @classmethod
    def _v_pfx(cls, v):
        return _nets(v)

class BGPPeerOut(BaseModel):
    id: str
    project_id: str
    name: str
    router_id: str
    peer_ip: str
    remote_as: int
    local_as: int
    has_password: bool = False
    advertised_prefixes: list[str] | None
    is_active: bool
    status: str
    speaker_id: str | None = None
    status_reason: str | None = None
    outer_ip: str | None = None
    learned_routes: list[dict] = []
    created_at: datetime

    class Config:
        from_attributes = True

# ═══════════════════════════════════════════════════════════════════════════════
# VPNAAS — IPSEC SITE-TO-SITE VPN (Phase 7.2)
# ═══════════════════════════════════════════════════════════════════════════════

class IKEPolicyIn(BaseModel):
    name: str
    auth_algorithm: str = "sha256"
    encryption_algorithm: str = "aes-256"
    phase1_negotiation_mode: str = "main"
    pfs: str = "group14"

class IKEPolicyOut(BaseModel):
    id: str
    name: str
    project_id: str
    auth_algorithm: str
    encryption_algorithm: str
    phase1_negotiation_mode: str
    pfs: str
    created_at: datetime

class IPsecPolicyIn(BaseModel):
    name: str
    auth_algorithm: str = "sha256"
    encryption_algorithm: str = "aes-256"
    pfs: str = "group14"
    transform_protocol: str = "esp"

class IPsecPolicyOut(BaseModel):
    id: str
    name: str
    project_id: str
    auth_algorithm: str
    encryption_algorithm: str
    pfs: str
    transform_protocol: str
    created_at: datetime

class VPNSiteConnectionIn(BaseModel):
    # values are interpolated into strongSwan ipsec.conf/ipsec.secrets: keep them to a safe alphabet
    name: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    router_id: str
    peer_address: str
    peer_id: str = Field(pattern=r"^[A-Za-z0-9@._:-]{1,128}$")
    peer_cidrs: list[str]
    psk: str = Field(min_length=8, max_length=128, pattern=r"^[^\s\"'#{}\\]+$")
    ikepolicy_id: str
    ipsecpolicy_id: str
    admin_state_up: bool = True

    @field_validator("peer_address")
    @classmethod
    def _v_addr(cls, v):
        return _host(v)

    @field_validator("peer_cidrs")
    @classmethod
    def _v_cidrs(cls, v):
        return _nets(v)

class VPNSiteConnectionOut(BaseModel):
    id: str
    name: str
    project_id: str
    router_id: str
    gateway_id: str | None = None
    peer_address: str
    peer_id: str
    peer_cidrs: list[str]
    ikepolicy_id: str
    ipsecpolicy_id: str
    status: str
    status_reason: str | None = None
    admin_state_up: bool
    created_at: datetime

# ── QoS Policies (Networking QoS Extension) ────────────────────────────────────────────────────────

class QosPolicyIn(BaseModel):
    name: str
    description: str | None = None
    shared: bool = False

class QosBwLimitRuleIn(BaseModel):
    max_kbps: int = Field(gt=0)
    max_burst_kbps: int = Field(default=0, ge=0)
    direction: Literal["egress", "ingress"] = "egress"

class QosDscpRuleIn(BaseModel):
    dscp_mark: int

    @field_validator("dscp_mark")
    @classmethod
    def known_value(cls, value: int) -> int:
        from .qos_ovn import DSCP_VALUES
        if value not in DSCP_VALUES:
            raise ValueError(f"dscp_mark must be one of {sorted(DSCP_VALUES)}")
        return value

# ── Subnet Pools ────────────────────────────────────────────────────────────────────────────

class SubnetPoolIn(BaseModel):
    name: str
    prefixes: list[str]         # e.g. ["10.0.0.0/8", "192.168.0.0/16"]
    default_prefixlen: int = 24
    min_prefixlen: int = 8
    max_prefixlen: int = 32
    shared: bool = False
    address_scope_id: str | None = None   # id or name of an address scope


class SubnetPoolUpdate(BaseModel):
    address_scope_id: str | None = None   # null takes the pool out of its scope


class AddressScopeIn(BaseModel):
    name: str
    ip_version: Literal[4, 6] = 4
    shared: bool = False


class AddressScopeUpdate(BaseModel):
    name: str | None = None
    shared: bool | None = None

# ── Port Forwarding (DNAT per-port) ─────────────────────────────────────────────────────────


class PortForwardingIn(BaseModel):
    """`internal_port_id`, `internal_ip_address` or both: networks of a project may use the same addresses."""
    protocol: Literal["tcp", "udp"] = "tcp"
    external_port: int = Field(ge=1, le=65535)
    internal_port: int = Field(ge=1, le=65535)
    internal_ip_address: str | None = None
    internal_port_id: str | None = None
    description: str | None = None

    @model_validator(mode="after")
    def _names_a_server(self):
        if not (self.internal_port_id or self.internal_ip_address):
            raise ValueError("internal_port_id or internal_ip_address is required")
        return self


class SegmentIn(BaseModel):
    network: str
    network_type: Literal["flat", "vlan", "geneve"]
    physical_network: str | None = None
    segmentation_id: int | None = None
    name: str | None = None


class SegmentUpdate(BaseModel):
    name: str | None = None


class RbacPolicyIn(BaseModel):
    object_type: Literal["network", "qos_policy", "subnetpool", "address_scope", "security_group"] = "network"
    object_id: str                                  # id or name of the object
    action: Literal["access_as_shared", "access_as_external"]
    target_project: str = Field(min_length=1)       # a project id, or "*" for every project


class RbacPolicyUpdate(BaseModel):
    target_project: str = Field(min_length=1)
