from pydantic import BaseModel, Field, field_validator


# ── Pydantic schemas ───────────────────────────────────────────────────────────
class ProjectIn(BaseModel):
    name: str
    description: str | None = None
    enabled: bool = True
    domain_id: str | None = None
    mfa_required: bool = False


class ProjectUpdate(BaseModel):
    description: str | None = None
    enabled: bool | None = None
    mfa_required: bool | None = None


class QuotaUpdate(BaseModel):
    max_instances: int | None = Field(default=None, ge=0)
    max_vcpus: int | None = Field(default=None, ge=0)
    max_ram_mb: int | None = Field(default=None, ge=0)
    max_volume_gb: int | None = Field(default=None, ge=0)
    max_networks: int | None = Field(default=None, ge=0)
    max_subnets: int | None = Field(default=None, ge=0)
    max_ports: int | None = Field(default=None, ge=0)
    max_routers: int | None = Field(default=None, ge=0)
    max_floating_ips: int | None = Field(default=None, ge=0)
    max_security_groups: int | None = Field(default=None, ge=0)
    max_zones: int | None = Field(default=None, ge=0)
    max_recordsets: int | None = Field(default=None, ge=0)
    max_buckets: int | None = Field(default=None, ge=0)
    max_object_gb: int | None = Field(default=None, ge=0)
    max_queues: int | None = Field(default=None, ge=0)
    max_message_mb: int | None = Field(default=None, ge=0)
    max_load_balancers: int | None = Field(default=None, ge=0)
    max_shares: int | None = Field(default=None, ge=0)
    max_share_gb: int | None = Field(default=None, ge=0)
    max_share_snapshots: int | None = Field(default=None, ge=0)
    max_containers: int | None = Field(default=None, ge=0)
    max_container_vcpus: int | None = Field(default=None, ge=0)
    max_container_ram_mb: int | None = Field(default=None, ge=0)
    max_leases: int | None = Field(default=None, ge=0)
    max_lease_instances: int | None = Field(default=None, ge=0)
    max_clusters: int | None = Field(default=None, ge=0)
    max_databases: int | None = Field(default=None, ge=0)
    max_scaling_groups: int | None = Field(default=None, ge=0)


class DomainQuotaUpdate(QuotaUpdate):
    pass


ROLES = ("admin", "member", "reader")


def _valid_role(v: str | None) -> str | None:
    if v is not None and v not in ROLES:
        raise ValueError(f"role must be one of: {', '.join(ROLES)}")
    return v


class UserIn(BaseModel):
    username: str
    email: str
    password: str
    project_id: str  # project name or id
    role: str = "member"
    is_domain_admin: bool = False

    _check_role = field_validator("role")(_valid_role)


class UserUpdate(BaseModel):
    email:    str | None = None
    password: str | None = None
    role:     str | None = None
    enabled:  bool | None = None
    is_domain_admin: bool | None = None

    _check_role = field_validator("role")(_valid_role)


class GroupIn(BaseModel):
    name:        str
    description: str | None = None


class ScopeIn(BaseModel):
    """Token scope: exactly one of project, domain (id or name) or system."""
    project: str | None = None
    domain: str | None = None
    system: bool = False


class LoginIn(BaseModel):
    username: str
    password: str
    project: str | None = None
    domain: str | None = None  # id or name; only needed when the username exists in several domains
    scope: ScopeIn | None = None
    totp: str | None = None   # the second factor of a user with MFA: a TOTP code or a recovery code


class AccessKeyIn(BaseModel):
    name: str = "default"


# ── Application Credential Schemas ────────────────────────────────────────────
class AppCredIn(BaseModel):
    name: str
    description: str | None = None
    roles: list[str] | None = None  # omitted: "member", or the user's own role when that is lower
    expires_at: str | None = None  # ISO 8601 datetime string, optional


class RotateIn(BaseModel):
    """Rotate an application credential's secret; the old one stays valid for grace_seconds (0 = dies now)."""
    grace_seconds: int = Field(0, ge=0, le=86400)


class AppCredTokenIn(BaseModel):
    """Auth request using an application credential (name+secret pair)."""
    application_credential_id: str | None = None
    application_credential_name: str | None = None
    application_credential_secret: str


class TrustIn(BaseModel):
    """Delegate `roles` in `project_id` (default: the caller's token project) to the trustee."""
    trustee_user_id: str                      # id or username
    project_id: str | None = None
    roles: list[str]
    expires_at: str | None = None             # ISO 8601
    remaining_uses: int | None = Field(None, ge=1)    # None = unlimited


class TrustTokenIn(BaseModel):
    trust_id: str


class ServiceTrustIn(BaseModel):
    service: str = Field(pattern="^[a-z][a-z-]{1,63}$")


class SwitchProjectIn(BaseModel):
    project_id: str


# ── Service Catalog ────────────────────────────────────────────────────────────

class ServiceIn(BaseModel):
    name: str
    type: str
    description: str | None = None
    enabled: bool = True


class EndpointIn(BaseModel):
    service_id: str
    interface: str = "public"
    region: str = "RegionOne"
    url: str
    enabled: bool = True


# ── Domain Management (Identity v3) ──────────────────────────────────────────────────────

class DomainIn(BaseModel):
    name: str
    description: str | None = None
    enabled: bool = True


class DomainUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    enabled: bool | None = None
    mfa_required: bool | None = None


# ── Centralized Audit Logging ──────────────────────────────────────────────────

class AuditLogIn(BaseModel):
    user_id: str | None = None
    username: str | None = None
    project_id: str | None = None
    action: str
    resource_type: str
    resource_id: str | None = None
    details: str | None = None
