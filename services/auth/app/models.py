import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


# ── ORM ────────────────────────────────────────────────────────────────────────
class Base(DeclarativeBase):
    pass


def new_id() -> str:
    return str(uuid.uuid4())


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Project(Base):
    __tablename__ = "auth_projects"
    id:          Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    __table_args__ = (UniqueConstraint("domain_id", "name", name="uq_auth_projects_domain_name"),)
    name:        Mapped[str] = mapped_column(String, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled:     Mapped[bool] = mapped_column(Boolean, default=True)
    domain_id:   Mapped[str] = mapped_column(String, ForeignKey("auth_domains.id"), default="default", server_default="default")
    mfa_required: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")   # users need a second factor here
    created_at:  Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ProjectQuota(Base):
    """Quota limits per project."""
    __tablename__ = "auth_project_quotas"
    project_id:    Mapped[str] = mapped_column(String, ForeignKey("auth_projects.id", ondelete="CASCADE"), primary_key=True)
    max_instances: Mapped[int] = mapped_column(Integer, default=10)
    max_vcpus:     Mapped[int] = mapped_column(Integer, default=20)
    max_ram_mb:    Mapped[int] = mapped_column(Integer, default=32768)
    max_volume_gb: Mapped[int] = mapped_column(Integer, default=100)
    max_networks: Mapped[int] = mapped_column(Integer, default=100, server_default="100")
    max_subnets: Mapped[int] = mapped_column(Integer, default=100, server_default="100")
    max_ports: Mapped[int] = mapped_column(Integer, default=500, server_default="500")
    max_routers: Mapped[int] = mapped_column(Integer, default=10, server_default="10")
    max_floating_ips: Mapped[int] = mapped_column(Integer, default=50, server_default="50")
    max_security_groups: Mapped[int] = mapped_column(Integer, default=20, server_default="20")
    max_zones: Mapped[int] = mapped_column(Integer, default=10, server_default="10")
    max_recordsets: Mapped[int] = mapped_column(Integer, default=200, server_default="200")
    max_buckets: Mapped[int] = mapped_column(Integer, default=100, server_default="100")
    max_object_gb: Mapped[int] = mapped_column(Integer, default=500, server_default="500")
    max_queues: Mapped[int] = mapped_column(Integer, default=100, server_default="100")
    max_message_mb: Mapped[int] = mapped_column(Integer, default=1024, server_default="1024")
    max_load_balancers: Mapped[int] = mapped_column(Integer, default=10, server_default="10")
    max_shares: Mapped[int] = mapped_column(Integer, default=10, server_default="10")
    max_share_gb: Mapped[int] = mapped_column(Integer, default=500, server_default="500")
    max_share_snapshots: Mapped[int] = mapped_column(Integer, default=20, server_default="20")
    max_containers: Mapped[int] = mapped_column(Integer, default=20, server_default="20")
    max_container_vcpus: Mapped[int] = mapped_column(Integer, default=20, server_default="20")
    max_container_ram_mb: Mapped[int] = mapped_column(Integer, default=20480, server_default="20480")
    max_leases: Mapped[int] = mapped_column(Integer, default=10, server_default="10")
    max_lease_instances: Mapped[int] = mapped_column(Integer, default=20, server_default="20")   # servers in all leases that did not end
    max_clusters: Mapped[int] = mapped_column(Integer, default=5, server_default="5")   # of Kubernetes; their servers count as servers
    max_databases: Mapped[int] = mapped_column(Integer, default=10, server_default="10")   # instances of database-api; their servers count as servers
    max_scaling_groups: Mapped[int] = mapped_column(Integer, default=10, server_default="10")   # their servers count as servers
    updated_at:    Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class User(Base):
    __tablename__ = "auth_users"
    id:            Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    __table_args__ = (UniqueConstraint("domain_id", "username", name="uq_auth_users_domain_username"),
                      UniqueConstraint("idp_id", "idp_subject", name="uq_auth_users_idp_subject"))
    username:      Mapped[str] = mapped_column(String, index=True)
    email:         Mapped[str] = mapped_column(String, unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String)
    project_id:    Mapped[str] = mapped_column(String, ForeignKey("auth_projects.id"))
    role:          Mapped[str] = mapped_column(String, default="member")   # admin | member | reader
    enabled:       Mapped[bool] = mapped_column(Boolean, default=True)
    domain_id:     Mapped[str] = mapped_column(String, ForeignKey("auth_domains.id"), default="default", server_default="default")
    is_domain_admin: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at:    Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # TOTP second factor. The secret itself is a key-manager secret; only its id is kept here.
    mfa_enabled:   Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    mfa_secret_id: Mapped[str | None] = mapped_column(String, nullable=True)       # set at enrolment, before it is confirmed
    mfa_recovery:  Mapped[str | None] = mapped_column(Text, nullable=True)         # JSON list of SHA-256 of the unused recovery codes
    mfa_last_step: Mapped[int | None] = mapped_column(Integer, nullable=True)      # last TOTP step used: a code works once
    mfa_failures:  Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    mfa_locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # SSO: a user made by an identity provider on first login (no usable password); the pair is unique
    idp_id:        Mapped[str | None] = mapped_column(String, ForeignKey("auth_identity_providers.id"), nullable=True, index=True)
    idp_subject:   Mapped[str | None] = mapped_column(String, nullable=True)


class Group(Base):
    __tablename__ = "auth_groups"
    id:          Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name:        Mapped[str] = mapped_column(String, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    project_id:  Mapped[str] = mapped_column(String, ForeignKey("auth_projects.id"))
    created_at:  Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("name", "project_id"),)


class GroupMember(Base):
    __tablename__ = "auth_group_members"
    group_id: Mapped[str] = mapped_column(String, ForeignKey("auth_groups.id"), primary_key=True)
    user_id:  Mapped[str] = mapped_column(String, ForeignKey("auth_users.id"),  primary_key=True)


class RevokedToken(Base):
    """Store revoked JTIs so logout works before expiry."""
    __tablename__ = "auth_revoked_tokens"
    jti:        Mapped[str] = mapped_column(String, primary_key=True)
    revoked_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)


class ServiceCatalogEntry(Base):
    """Registered service (e.g. compute, image, network)."""
    __tablename__ = "auth_services"
    id:           Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name:         Mapped[str] = mapped_column(String, unique=True, index=True)
    type:         Mapped[str] = mapped_column(String)           # compute | image | network | …
    description:  Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled:      Mapped[bool] = mapped_column(Boolean, default=True)
    created_at:   Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ServiceEndpoint(Base):
    """Endpoint URL for a registered service."""
    __tablename__ = "auth_service_endpoints"
    id:           Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    service_id:   Mapped[str] = mapped_column(String, ForeignKey("auth_services.id", ondelete="CASCADE"))
    interface:    Mapped[str] = mapped_column(String, default="public")  # public | internal | admin
    region:       Mapped[str] = mapped_column(String, default="RegionOne")
    url:          Mapped[str] = mapped_column(String)
    enabled:      Mapped[bool] = mapped_column(Boolean, default=True)
    created_at:   Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AccessKey(Base):
    __tablename__ = "auth_access_keys"
    id:              Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    access_key_id:   Mapped[str] = mapped_column(String, unique=True, index=True)
    secret_key_hash: Mapped[str] = mapped_column(String)
    user_id:         Mapped[str] = mapped_column(String, ForeignKey("auth_users.id"))
    project_id:      Mapped[str] = mapped_column(String, ForeignKey("auth_projects.id"))
    name:            Mapped[str] = mapped_column(String, default="default")
    enabled:         Mapped[bool] = mapped_column(Boolean, default=True)
    created_at:      Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Domain(Base):
    """CloudX Identity Domain (top-level organizational unit)."""
    __tablename__ = "auth_domains"
    id:          Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name:        Mapped[str] = mapped_column(String, unique=True, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled:     Mapped[bool] = mapped_column(Boolean, default=True)
    mfa_required: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")   # ... in every project of it
    created_at:  Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class DomainQuota(Base):
    """Aggregate caps across every project of a domain (NULL = no cap)."""
    __tablename__ = "auth_domain_quotas"
    domain_id: Mapped[str] = mapped_column(String, ForeignKey("auth_domains.id", ondelete="CASCADE"), primary_key=True)
    max_instances: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_vcpus: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_ram_mb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_volume_gb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_networks: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_subnets: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_ports: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_routers: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_floating_ips: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_security_groups: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_zones: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_recordsets: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_buckets: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_object_gb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_queues: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_message_mb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_load_balancers: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_shares: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_share_gb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_share_snapshots: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_containers: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_container_vcpus: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_container_ram_mb: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_leases: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_lease_instances: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_clusters: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_databases: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_scaling_groups: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ApplicationCredential(Base):
    """Application Credentials — pre-scoped tokens for automation/CI."""
    __tablename__ = "auth_application_credentials"
    id:          Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name:        Mapped[str] = mapped_column(String, index=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_id:     Mapped[str] = mapped_column(String, ForeignKey("auth_users.id"))
    project_id:  Mapped[str] = mapped_column(String, ForeignKey("auth_projects.id"))
    # Roles that this credential can exercise (comma-separated list, e.g. "member,reader")
    roles:       Mapped[str] = mapped_column(String, default="member")
    secret_hash: Mapped[str] = mapped_column(String)     # bcrypt of the plaintext secret
    expires_at:  Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    enabled:     Mapped[bool] = mapped_column(Boolean, default=True)
    created_at:  Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # rotation: the secret that was replaced stays valid until previous_valid_until (grace period)
    previous_secret_hash:  Mapped[str | None] = mapped_column(String, nullable=True)
    previous_valid_until:  Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    __table_args__ = (UniqueConstraint("name", "user_id"),)


class AuditLog(Base):
    """Centralized Audit Logging for resource mutations."""
    __tablename__ = "auth_audit_logs"
    id:            Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    user_id:       Mapped[str | None] = mapped_column(String, nullable=True)
    username:      Mapped[str | None] = mapped_column(String, nullable=True)
    project_id:    Mapped[str | None] = mapped_column(String, nullable=True)
    action:        Mapped[str] = mapped_column(String, index=True)
    resource_type: Mapped[str] = mapped_column(String, index=True)
    resource_id:   Mapped[str | None] = mapped_column(String, nullable=True)
    details:       Mapped[str | None] = mapped_column(Text, nullable=True)
    timestamp:     Mapped[datetime] = mapped_column(DateTime, default=utcnow)

class RoleAssignment(Base):
    """Per-project role of a user; overrides User.role (the default) inside that project."""
    __tablename__ = "auth_role_assignments"
    user_id:    Mapped[str] = mapped_column(String, ForeignKey("auth_users.id", ondelete="CASCADE"), primary_key=True)
    project_id: Mapped[str] = mapped_column(String, ForeignKey("auth_projects.id", ondelete="CASCADE"), primary_key=True)
    role:       Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Trust(Base):
    """A trustor delegates some of their roles in one project to a trustee, who redeems it for a token. The trustee is a user, or
    a service that goes on with a job of the trustor when their own token is gone."""
    __tablename__ = "auth_trusts"
    id:              Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    trustor_user_id: Mapped[str] = mapped_column(String, ForeignKey("auth_users.id", ondelete="CASCADE"), index=True)
    trustee_user_id: Mapped[str | None] = mapped_column(String, ForeignKey("auth_users.id", ondelete="CASCADE"), index=True, nullable=True)
    service:         Mapped[str | None] = mapped_column(String(64), nullable=True)
    project_id:      Mapped[str] = mapped_column(String, ForeignKey("auth_projects.id", ondelete="CASCADE"))
    roles:           Mapped[str] = mapped_column(String)                    # csv, in order; the first is the primary role
    expires_at:      Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    remaining_uses:  Mapped[int | None] = mapped_column(Integer, nullable=True)   # None = unlimited
    revoked:         Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    created_at:      Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ProjectPolicyRule(Base):
    """A per-project policy rule (shared.policy): ANDed with the effective rule of `action`, so it can only narrow."""
    __tablename__ = "auth_project_policy_rules"
    project_id: Mapped[str] = mapped_column(String, ForeignKey("auth_projects.id", ondelete="CASCADE"), primary_key=True)
    action:     Mapped[str] = mapped_column(String, primary_key=True)
    rule:       Mapped[str] = mapped_column(Text)
    updated_by: Mapped[str | None] = mapped_column(String, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class WebAuthnCredential(Base):
    """A security key (WebAuthn credential) a user registered as a second factor. Only the public key is stored."""
    __tablename__ = "auth_webauthn_credentials"
    id:            Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    user_id:       Mapped[str] = mapped_column(String, ForeignKey("auth_users.id", ondelete="CASCADE"), index=True)
    credential_id: Mapped[str] = mapped_column(String, unique=True)        # base64url, as the browser reports it
    public_key:    Mapped[str] = mapped_column(Text)                       # COSE key, base64url
    sign_count:    Mapped[int] = mapped_column(Integer, default=0)
    name:          Mapped[str] = mapped_column(String)
    created_at:    Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_used_at:  Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class WebAuthnChallenge(Base):
    """A pending registration or login ceremony. Used once; kept in the database so any controller can finish it."""
    __tablename__ = "auth_webauthn_challenges"
    id:         Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    user_id:    Mapped[str] = mapped_column(String, ForeignKey("auth_users.id", ondelete="CASCADE"), index=True)
    purpose:    Mapped[str] = mapped_column(String)          # "register" | "login"
    challenge:  Mapped[str] = mapped_column(String)          # base64url
    data:       Mapped[str | None] = mapped_column(Text, nullable=True)   # login: the scope asked for, as JSON
    expires_at: Mapped[datetime] = mapped_column(DateTime)


class IdentityProvider(Base):
    """An external identity provider (OpenID Connect) whose users sign in to one domain."""
    __tablename__ = "auth_identity_providers"
    id:               Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name:             Mapped[str] = mapped_column(String, unique=True, index=True)
    display_name:     Mapped[str | None] = mapped_column(String, nullable=True)
    domain_id:        Mapped[str] = mapped_column(String, ForeignKey("auth_domains.id"))
    protocol:         Mapped[str] = mapped_column(String, default="oidc")       # oidc | saml
    issuer:           Mapped[str] = mapped_column(String)
    discovery_url:    Mapped[str | None] = mapped_column(String, nullable=True)   # when the provider is reached at another address
    client_id:        Mapped[str] = mapped_column(String)
    client_secret_id: Mapped[str | None] = mapped_column(String, nullable=True)   # a key-manager secret; the value never in this DB
    scopes:           Mapped[str] = mapped_column(String, default="openid profile email")
    username_claim:   Mapped[str] = mapped_column(String, default="preferred_username")
    groups_claim:     Mapped[str] = mapped_column(String, default="groups")
    redirect_uris:    Mapped[str] = mapped_column(Text, default="[]")              # JSON list
    mfa_trusted:      Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    enabled:          Mapped[bool] = mapped_column(Boolean, default=True, server_default="1")
    created_at:       Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class IdpMapping(Base):
    """A group of the provider (or "*") gives a role (member or reader) in a project of the provider's domain."""
    __tablename__ = "auth_idp_mappings"
    id:         Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    idp_id:     Mapped[str] = mapped_column(String, ForeignKey("auth_identity_providers.id", ondelete="CASCADE"), index=True)
    group:      Mapped[str] = mapped_column(String)
    project_id: Mapped[str] = mapped_column(String, ForeignKey("auth_projects.id", ondelete="CASCADE"))
    role:       Mapped[str] = mapped_column(String)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (UniqueConstraint("idp_id", "group", "project_id", name="uq_auth_idp_mappings"),)


class SsoRequest(Base):
    """A login waiting at the provider: the state of a code flow, the request id of a device flow, or a SAML login
    (nonce = the AuthnRequest ID; after the ACS: claims = the checked identity, code_verifier = hash of the one-time code).
    Used once."""
    __tablename__ = "auth_sso_requests"
    id:            Mapped[str] = mapped_column(String, primary_key=True)
    idp_id:        Mapped[str] = mapped_column(String, ForeignKey("auth_identity_providers.id", ondelete="CASCADE"))
    kind:          Mapped[str] = mapped_column(String)                     # code | device | saml
    code_verifier: Mapped[str | None] = mapped_column(String, nullable=True)
    nonce:         Mapped[str | None] = mapped_column(String, nullable=True)
    redirect_uri:  Mapped[str | None] = mapped_column(String, nullable=True)
    project:       Mapped[str | None] = mapped_column(String, nullable=True)
    device_code:   Mapped[str | None] = mapped_column(Text, nullable=True)
    interval:      Mapped[int | None] = mapped_column(Integer, nullable=True)
    next_poll_at:  Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at:    Mapped[datetime] = mapped_column(DateTime)
    claims:        Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON, SAML only
