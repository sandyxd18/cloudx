"""What load-balancer-api takes. What depends on the load balancer (its type, its other listeners) is in checks.py."""
import ipaddress
import re
from datetime import datetime, timezone
from typing import Annotated, Literal

from cryptography import x509
from pydantic import AfterValidator, BaseModel, Field, field_validator, model_validator

from . import pem

NAME_PATTERN = r"^[\w .-]{1,128}$"
NAME = Field(..., pattern=NAME_PATTERN)
Name = Annotated[str, Field(pattern=NAME_PATTERN)]
Port = Annotated[int, Field(ge=1, le=65535)]
Seconds = Annotated[int, Field(ge=1, le=86400)]
Algorithm = Literal["ROUND_ROBIN", "LEAST_CONNECTIONS", "SOURCE_IP"]


def _address(value: str) -> str:
    ip = ipaddress.ip_address(value)
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or getattr(ip, "scope_id", None):
        raise ValueError("not the address of a server")
    return str(ip)


def _cidr(value: str) -> str:
    return str(ipaddress.ip_network(value, strict=False))


Address = Annotated[str, AfterValidator(_address)]
Cidr = Annotated[str, AfterValidator(_cidr)]


class LoadBalancerIn(BaseModel):
    name: str = NAME
    lb_type: Literal["NLB", "ALB"]
    vip_network_id: str
    vip_subnet_id: str | None = None
    floating_network: str | None = None  # also give the VIP a floating IP from this external network
    topology: Literal["SINGLE", "ACTIVE_STANDBY"] | None = None   # of an ALB; empty: ACTIVE_STANDBY when two nodes can

    @model_validator(mode="after")
    def _of_an_alb(self):
        if self.topology and self.lb_type == "NLB":
            raise ValueError("topology is for an ALB: an NLB runs on every node")
        return self


class LoadBalancerUpdate(BaseModel):
    name: Name | None = None
    managed_security_group: Literal[True] | None = None   # there is no way back: the group goes with the address
    topology: Literal["SINGLE", "ACTIVE_STANDBY"] | None = None


def check_ca(text: str, field: str = "client_ca_pem") -> None:
    try:
        x509.load_pem_x509_certificates(text.encode())
    except ValueError:
        raise ValueError(f"{field} is not a PEM certificate bundle") from None


def check_crl(text: str) -> None:
    try:
        crl = x509.load_pem_x509_crl(text.encode())
    except ValueError:
        raise ValueError("client_crl_pem is not a PEM CRL") from None
    # haproxy rejects every client certificate of the CA once its CRL has expired
    if crl.next_update_utc and crl.next_update_utc < datetime.now(timezone.utc):
        raise ValueError("client_crl_pem has expired (next_update is in the past)")


TLS13 = ("TLS_AES_128_GCM_SHA256", "TLS_AES_256_GCM_SHA384", "TLS_CHACHA20_POLY1305_SHA256")
TLS12 = tuple(f"ECDHE-{k}-{c}" for k in ("ECDSA", "RSA") for c in ("AES128-GCM-SHA256", "AES256-GCM-SHA384", "CHACHA20-POLY1305", "AES128-SHA256", "AES256-SHA384")) \
    + ("AES128-GCM-SHA256", "AES256-GCM-SHA384")   # the last two: for clients without ECDHE


def _cipher(value: str) -> str:
    if value not in TLS13 + TLS12:
        raise ValueError(f"not one of {', '.join(TLS13 + TLS12)}")
    return value


Cipher = Annotated[str, AfterValidator(_cipher)]
Unique = AfterValidator(lambda values: list(dict.fromkeys(values)) or None)   # an empty list is none


class ListenerOptions(BaseModel):
    certificate_id: str | None = None
    client_authentication: Literal["NONE", "OPTIONAL", "MANDATORY"] = "NONE"
    client_ca_pem: str | None = Field(default=None, max_length=65536)
    client_crl_pem: str | None = Field(default=None, max_length=1048576)
    connection_limit: int | None = Field(default=None, ge=1, le=100_000)
    timeout_client: Seconds | None = None
    timeout_connect: Seconds | None = None
    timeout_server: Seconds | None = None
    insert_headers: list[Literal["X-Forwarded-Proto", "X-Forwarded-Port"]] | None = Field(default=None, max_length=2)
    allowed_cidrs: list[Cidr] | None = Field(default=None, min_length=1, max_length=40)
    sni_certificate_ids: Annotated[list[str], Field(max_length=50), Unique] | None = None
    tls_min_version: Literal["1.2", "1.3"] | None = None
    tls_ciphers: Annotated[list[Cipher], Unique] | None = None
    http2: bool | None = None


class ListenerIn(ListenerOptions):
    name: str = NAME
    protocol: Literal["TCP", "UDP", "HTTP", "HTTPS"]
    protocol_port: Port

    @model_validator(mode="after")
    def _client_auth(self):
        if (self.client_authentication != "NONE") != (self.client_ca_pem is not None):
            raise ValueError("client_ca_pem is required with client_authentication OPTIONAL/MANDATORY and not allowed otherwise")
        if self.client_ca_pem is not None:
            if self.protocol != "HTTPS" or not self.certificate_id:
                raise ValueError("client certificates need an HTTPS listener with a server certificate")
            check_ca(self.client_ca_pem)
        if self.client_crl_pem is not None:
            if self.client_ca_pem is None:
                raise ValueError("client_crl_pem needs client_ca_pem")
            check_crl(self.client_crl_pem)
        return self


class ListenerUpdate(ListenerOptions):
    """A field that is left out stays as it is, null takes it away. The protocol and the port are those of the listener's life."""
    name: Name | None = None
    default_pool_id: str | None = None


class CertificateUpdate(BaseModel):
    """A pair in PEM, the certificate first and its chain after it, or a certificate container of key-manager."""
    name: Name | None = None
    container_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{1,64}$")
    certificate_pem: str | None = Field(default=None, max_length=262144)
    private_key_pem: str | None = Field(default=None, max_length=65536)

    def pair(self) -> pem.Pair:
        return pem.read(self.certificate_pem, self.private_key_pem)

    @model_validator(mode="after")
    def _source(self):
        given = (self.certificate_pem is not None, self.private_key_pem is not None)
        if any(given) and self.container_id:
            raise ValueError("give container_id, or certificate_pem and private_key_pem")
        if any(given) and not all(given):
            raise ValueError("certificate_pem and private_key_pem go together")
        if any(given):
            self.pair()
        return self


class CertificateIn(CertificateUpdate):
    @model_validator(mode="after")
    def _whole(self):
        if not self.container_id and not (self.certificate_pem and self.name):
            raise ValueError("give container_id, or name, certificate_pem and private_key_pem")
        return self


class PersistenceIn(BaseModel):
    type: Literal["COOKIE", "SOURCE_IP"]
    cookie_name: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    timeout: int | None = Field(default=None, ge=1, le=604800)

    @model_validator(mode="after")
    def _combo(self):
        if self.cookie_name and self.type != "COOKIE":
            raise ValueError("cookie_name needs type COOKIE")
        return self


class MemberOptions(BaseModel):
    name: Name | None = None
    weight: int = Field(default=1, ge=0, le=256)
    backup: bool = False
    monitor_address: Address | None = None
    monitor_port: Port | None = None


class MemberIn(MemberOptions):
    address: Address
    protocol_port: Port | None = None   # left out: the port of the pool
    instance_id: str | None = None


class MemberUpdate(MemberOptions):
    weight: int | None = Field(default=None, ge=0, le=256)
    backup: bool | None = None


class PoolOptions(BaseModel):
    lb_algorithm: Algorithm = "ROUND_ROBIN"
    session_persistence: PersistenceIn | None = None
    proxy_protocol: Literal["V1", "V2"] | None = None
    member_tls: bool = False
    member_ca_pem: str | None = Field(default=None, max_length=262144)
    member_tls_name: str | None = Field(default=None, pattern=r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")

    @field_validator("member_ca_pem")
    @classmethod
    def _ca(cls, value):
        if value is not None:
            check_ca(value, "member_ca_pem")
        return value


class PoolIn(PoolOptions):
    name: str = NAME
    server_group_id: str | None = None
    protocol_port: Port
    members: list[MemberIn] | None = None


class PoolUpdate(PoolOptions):
    name: Name | None = None
    lb_algorithm: Algorithm | None = None
    protocol_port: Port | None = None
    member_tls: bool | None = None


class HealthMonitorIn(BaseModel):
    type: Literal["TCP", "UDP", "HTTP", "HTTPS"]
    delay: int = Field(default=5, ge=1, le=3600)
    timeout: int = Field(default=5, ge=1, le=3600)
    max_retries: int = Field(default=3, ge=1, le=10)
    url_path: str = Field(default="/", pattern=r"^/[A-Za-z0-9._~/%?&=+-]{0,200}$")
    http_method: Literal["GET", "HEAD", "OPTIONS", "POST", "PUT"] = "GET"
    expected_codes: str | None = Field(default=None, pattern=r"^[1-5]\d\d(-[1-5]\d\d)?(,[1-5]\d\d(-[1-5]\d\d)?){0,20}$")

    @field_validator("type", mode="before")
    @classmethod
    def _no_ping(cls, value):
        if value == "PING":
            raise ValueError("PING is not supported: a server that answers it may not serve anything. Use TCP, or HTTP on an ALB")
        return value

    @model_validator(mode="after")
    def _combo(self):
        if self.timeout > self.delay:
            raise ValueError("timeout must not be longer than delay")
        if self.type not in ("HTTP", "HTTPS") and (self.url_path != "/" or self.http_method != "GET" or self.expected_codes):
            raise ValueError("url_path, http_method and expected_codes need type HTTP or HTTPS")
        for part in (self.expected_codes or "").split(","):
            first, _, last = part.partition("-")
            if last and last < first:
                raise ValueError(f"expected_codes: {part} is no range")
        return self


class HealthMonitorUpdate(BaseModel):   # loose on purpose: the merged result is validated by HealthMonitorIn
    type: str | None = None
    delay: int | None = None
    timeout: int | None = None
    max_retries: int | None = None
    url_path: str | None = None
    http_method: str | None = None
    expected_codes: str | None = None


_URL = r"^https?://[A-Za-z0-9._~:/?&=+@,;*()-]{1,500}$"  # no %, $, { or quotes: haproxy expands them in redirect targets


class L7PolicyIn(BaseModel):
    name: str = NAME
    action: str = Field(default="REDIRECT_TO_POOL", pattern="^(REDIRECT_TO_POOL|REJECT|REDIRECT_TO_URL|REDIRECT_PREFIX)$")
    position: int = Field(default=1, ge=1, le=1000)
    redirect_pool_id: str | None = None
    redirect_url: str | None = Field(default=None, pattern=_URL)
    redirect_prefix: str | None = Field(default=None, pattern=_URL)
    redirect_http_code: int | None = Field(default=None, ge=301, le=308)
    admin_state_up: bool = True

    @model_validator(mode="after")
    def _combo(self):
        need = {"REDIRECT_TO_POOL": "redirect_pool_id", "REDIRECT_TO_URL": "redirect_url",
                "REDIRECT_PREFIX": "redirect_prefix"}.get(self.action)
        for f in ("redirect_pool_id", "redirect_url", "redirect_prefix"):
            if (f == need) != (getattr(self, f) is not None):
                raise ValueError(f"{self.action} takes {need or 'no redirect target'} and nothing else")
        if self.redirect_http_code is not None and need not in ("redirect_url", "redirect_prefix"):
            raise ValueError("redirect_http_code only applies to REDIRECT_TO_URL / REDIRECT_PREFIX")
        if self.redirect_http_code not in (None, 301, 302, 303, 307, 308):
            raise ValueError("redirect_http_code must be 301, 302, 303, 307 or 308")
        return self


class L7PolicyUpdate(BaseModel):  # loose on purpose: the merged result is validated by L7PolicyIn
    name: str | None = None
    action: str | None = None
    position: int | None = None
    redirect_pool_id: str | None = None
    redirect_url: str | None = None
    redirect_prefix: str | None = None
    redirect_http_code: int | None = None
    admin_state_up: bool | None = None


class L7RuleIn(BaseModel):
    type: str = Field(pattern="^(PATH|HOST_NAME|FILE_TYPE|HEADER|COOKIE|SSL_CONN_HAS_CERT|SSL_VERIFY_RESULT|SSL_DN_FIELD)$")
    compare_type: str = Field(default="STARTS_WITH", pattern="^(STARTS_WITH|ENDS_WITH|EQUAL_TO|CONTAINS|REGEX)$")
    value: str = Field(pattern=r"^[A-Za-z0-9._~/%?&=+*:^()|\[\]-]{1,200}$")
    key: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    invert: bool = False
    admin_state_up: bool = True

    @model_validator(mode="after")
    def _combo(self):
        if (self.type in ("HEADER", "COOKIE", "SSL_DN_FIELD")) != (self.key is not None):
            raise ValueError("key is required for HEADER / COOKIE / SSL_DN_FIELD rules and not allowed otherwise")
        if self.type == "SSL_CONN_HAS_CERT" and not (self.compare_type == "EQUAL_TO" and self.value.upper() in ("TRUE", "FALSE")):
            raise ValueError("SSL_CONN_HAS_CERT takes EQUAL_TO TRUE or FALSE")
        if self.type == "SSL_VERIFY_RESULT" and not (self.compare_type == "EQUAL_TO" and self.value.isdigit()):
            raise ValueError("SSL_VERIFY_RESULT takes EQUAL_TO and an OpenSSL verify code (0 = verified)")
        if self.type == "FILE_TYPE" and self.compare_type not in ("EQUAL_TO", "REGEX"):
            raise ValueError("FILE_TYPE takes EQUAL_TO or REGEX")
        if self.compare_type != "REGEX" and re.search(r"[\^()|\[\]]", self.value):
            raise ValueError("regex characters need compare_type REGEX")
        if self.compare_type == "REGEX":
            try:
                re.compile(self.value)
            except re.error as exc:
                raise ValueError(f"not a regular expression: {exc}") from None
        return self


class L7RuleUpdate(BaseModel):
    type: str | None = None
    compare_type: str | None = None
    value: str | None = None
    key: str | None = None
    invert: bool | None = None
    admin_state_up: bool | None = None


class MemberStatusIn(BaseModel):
    statuses: dict[str, str]  # member id -> ONLINE | OFFLINE


class Applied(BaseModel):
    revision: int
    error: str | None = None
    active: bool | None = None   # of two sides: this one has the address


class ReportIn(BaseModel):
    """What a node runs: the revision of each of its ALBs, or why the last one could not be loaded, and everything that is still there."""
    applied: dict[str, Applied] = {}
    running: list[str] = []


class Counted(BaseModel):
    active_connections: int = Field(ge=0, default=0)
    total_connections: int = Field(ge=0, default=0)
    requests: int = Field(ge=0, default=0)
    errors: int = Field(ge=0, default=0)
    bytes_in: int = Field(ge=0, default=0)
    bytes_out: int = Field(ge=0, default=0)


class StatisticsIn(BaseModel):
    """load balancer id -> id of itself, a listener or a member -> what was counted."""
    load_balancers: dict[str, dict[str, Counted]]
