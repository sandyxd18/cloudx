"""Tables of load-balancer-api."""
import uuid
from datetime import datetime

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, ForeignKey, Integer, String, UniqueConstraint, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

SINGLE, PAIR = "SINGLE", "ACTIVE_STANDBY"   # LoadBalancer.topology


class Base(DeclarativeBase):
    pass


def new_id() -> str:
    return str(uuid.uuid4())


def now() -> datetime:
    return datetime.utcnow()


class LoadBalancer(Base):
    __tablename__ = "lb_load_balancers"

    id:              Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name:            Mapped[str] = mapped_column(String, index=True)
    project_id:      Mapped[str] = mapped_column(String, index=True)
    lb_type:         Mapped[str] = mapped_column(String)  # NLB | ALB
    vip_address:     Mapped[str | None] = mapped_column(String, nullable=True)
    vip_network_id:  Mapped[str | None] = mapped_column(String, nullable=True)
    vip_port_id:     Mapped[str | None] = mapped_column(String, nullable=True)
    vip_floating_ip_id: Mapped[str | None] = mapped_column(String, nullable=True)
    vip_floating_ip: Mapped[str | None] = mapped_column(String, nullable=True)
    vip_mac:         Mapped[str | None] = mapped_column(String, nullable=True)
    vip_port_name:   Mapped[str | None] = mapped_column(String, nullable=True)
    vip_switch:      Mapped[str | None] = mapped_column(String, nullable=True)
    vip_prefix:      Mapped[int | None] = mapped_column(Integer, nullable=True)
    vip_gateway:     Mapped[str | None] = mapped_column(String, nullable=True)
    host:            Mapped[str | None] = mapped_column(String, nullable=True)  # ALB: the node that answers for the address
    topology:        Mapped[str] = mapped_column(String, default=SINGLE, server_default=SINGLE)   # of an ALB (nodes.py)
    wanted_host:     Mapped[str | None] = mapped_column(String, nullable=True)    # the side that was asked to take the address, and when
    wanted_at:       Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    provisioning_status: Mapped[str] = mapped_column(String, default="PENDING_CREATE")   # | ACTIVE | PENDING_UPDATE | PENDING_DELETE | ERROR
    operating_status:    Mapped[str] = mapped_column(String, default="OFFLINE")
    status_reason:       Mapped[str | None] = mapped_column(String, nullable=True)
    # every change adds one to `revision`. It is there once OVN or the node (applied) and networking-api (network) have it too
    revision:            Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    applied_revision:    Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    network_revision:    Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    managed_security_group: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("false"))   # false: made before 2.0
    delete_requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deleted_by:          Mapped[dict | None] = mapped_column(JSON, nullable=True)   # for the event, which is sent when it is gone
    created_at:      Mapped[datetime] = mapped_column(DateTime, default=now)
    sides:           Mapped[list["LBSide"]] = relationship("LBSide", viewonly=True, lazy="selectin", order_by="LBSide.created_at, LBSide.id")


class LBSide(Base):
    """One of the two nodes of an ACTIVE_STANDBY ALB."""
    __tablename__ = "lb_sides"
    __table_args__ = (UniqueConstraint("load_balancer_id", "host", name="uq_lb_sides_load_balancer_id_host"),)

    id:               Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    load_balancer_id: Mapped[str] = mapped_column(String, ForeignKey("lb_load_balancers.id"))
    host:             Mapped[str] = mapped_column(String)
    port_id:          Mapped[str | None] = mapped_column(String, nullable=True)   # empty: networking-api has not made it yet
    port_name:        Mapped[str | None] = mapped_column(String, nullable=True)
    mac:              Mapped[str | None] = mapped_column(String, nullable=True)
    address:          Mapped[str | None] = mapped_column(String, nullable=True)
    applied_revision: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    error:            Mapped[str | None] = mapped_column(String, nullable=True)
    stopped:          Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))   # while it is deleted
    created_at:       Mapped[datetime] = mapped_column(DateTime, default=now)


class Listener(Base):
    __tablename__ = "lb_listeners"

    id:                Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    load_balancer_id:  Mapped[str] = mapped_column(String, ForeignKey("lb_load_balancers.id"))
    name:              Mapped[str] = mapped_column(String)
    protocol:          Mapped[str] = mapped_column(String)  # TCP | HTTP | HTTPS | UDP
    protocol_port:     Mapped[int] = mapped_column(Integer)
    default_pool_id:   Mapped[str | None] = mapped_column(String, nullable=True)
    certificate_id:    Mapped[str | None] = mapped_column(String, nullable=True)
    client_authentication: Mapped[str] = mapped_column(String, default="NONE", server_default="NONE")  # NONE | OPTIONAL | MANDATORY
    client_ca_pem:     Mapped[str | None] = mapped_column(String, nullable=True)
    client_crl_pem:    Mapped[str | None] = mapped_column(String, nullable=True)
    connection_limit:  Mapped[int | None] = mapped_column(Integer, nullable=True)
    timeout_client:    Mapped[int | None] = mapped_column(Integer, nullable=True)   # seconds; empty: the defaults of haproxy_cfg
    timeout_connect:   Mapped[int | None] = mapped_column(Integer, nullable=True)
    timeout_server:    Mapped[int | None] = mapped_column(Integer, nullable=True)
    insert_headers:    Mapped[list | None] = mapped_column(JSON, nullable=True)
    allowed_cidrs:     Mapped[list | None] = mapped_column(JSON, nullable=True)     # empty: everybody
    sni_certificate_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)   # besides certificate_id, for other names
    tls_min_version:   Mapped[str | None] = mapped_column(String, nullable=True)    # empty: 1.2
    tls_ciphers:       Mapped[list | None] = mapped_column(JSON, nullable=True)     # empty: those of OpenSSL
    http2:             Mapped[bool | None] = mapped_column(Boolean, nullable=True)  # empty: yes
    created_at:        Mapped[datetime] = mapped_column(DateTime, default=now)


class Pool(Base):
    __tablename__ = "lb_pools"

    id:               Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    load_balancer_id: Mapped[str] = mapped_column(String, ForeignKey("lb_load_balancers.id"))
    listener_id:      Mapped[str] = mapped_column(String, ForeignKey("lb_listeners.id"))
    name:             Mapped[str] = mapped_column(String)
    protocol:         Mapped[str] = mapped_column(String)
    lb_algorithm:     Mapped[str] = mapped_column(String, default="ROUND_ROBIN")
    server_group_id:  Mapped[str | None] = mapped_column(String, nullable=True)
    protocol_port:    Mapped[int | None] = mapped_column(Integer, nullable=True)   # of a member that does not say; empty: made before 2.0
    session_persistence: Mapped[dict | None] = mapped_column(JSON, nullable=True)  # {type, cookie_name, timeout}
    proxy_protocol:   Mapped[str | None] = mapped_column(String, nullable=True)    # V1 | V2
    member_tls:       Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    member_ca_pem:    Mapped[str | None] = mapped_column(String, nullable=True)    # empty: any certificate will do
    member_tls_name:  Mapped[str | None] = mapped_column(String, nullable=True)    # what their certificate must be for
    created_at:       Mapped[datetime] = mapped_column(DateTime, default=now)


class Member(Base):
    __tablename__ = "lb_members"

    id:               Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    pool_id:          Mapped[str] = mapped_column(String, ForeignKey("lb_pools.id"))
    name:             Mapped[str | None] = mapped_column(String, nullable=True)
    instance_id:      Mapped[str | None] = mapped_column(String, nullable=True)
    address:          Mapped[str] = mapped_column(String)
    protocol_port:    Mapped[int] = mapped_column(Integer)
    weight:           Mapped[int] = mapped_column(Integer, default=1)
    backup:           Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    monitor_address:  Mapped[str | None] = mapped_column(String, nullable=True)
    monitor_port:     Mapped[int | None] = mapped_column(Integer, nullable=True)
    operating_status: Mapped[str] = mapped_column(String, default="ONLINE")
    created_at:       Mapped[datetime] = mapped_column(DateTime, default=now)


class HealthMonitor(Base):
    __tablename__ = "lb_health_monitors"

    id:          Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    pool_id:     Mapped[str] = mapped_column(String, ForeignKey("lb_pools.id"))
    type:        Mapped[str] = mapped_column(String)  # TCP | UDP | HTTP | HTTPS (PING: an NLB made before 2.0, no check)
    delay:       Mapped[int] = mapped_column(Integer, default=5)
    timeout:     Mapped[int] = mapped_column(Integer, default=5)
    max_retries: Mapped[int] = mapped_column(Integer, default=3)
    url_path:    Mapped[str] = mapped_column(String, default="/")
    http_method: Mapped[str] = mapped_column(String, default="GET", server_default="GET")
    expected_codes: Mapped[str | None] = mapped_column(String, nullable=True)   # empty: 2xx and 3xx
    created_at:  Mapped[datetime] = mapped_column(DateTime, default=now)


class L7Policy(Base):
    __tablename__ = "lb_l7policies"

    id:               Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    listener_id:      Mapped[str] = mapped_column(String, ForeignKey("lb_listeners.id"))
    name:             Mapped[str] = mapped_column(String)
    action:           Mapped[str] = mapped_column(String)  # REDIRECT_TO_POOL | REDIRECT_TO_URL | REDIRECT_PREFIX | REJECT
    position:         Mapped[int] = mapped_column(Integer, default=1)
    redirect_pool_id: Mapped[str | None] = mapped_column(String, nullable=True)
    redirect_url:     Mapped[str | None] = mapped_column(String, nullable=True)
    redirect_prefix:  Mapped[str | None] = mapped_column(String, nullable=True)
    redirect_http_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    admin_state_up:   Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    created_at:       Mapped[datetime] = mapped_column(DateTime, default=now)


class L7Rule(Base):
    __tablename__ = "lb_l7rules"

    id:           Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    policy_id:    Mapped[str] = mapped_column(String, ForeignKey("lb_l7policies.id"))
    type:         Mapped[str] = mapped_column(String)          # PATH | HOST_NAME | FILE_TYPE | HEADER | COOKIE
    compare_type: Mapped[str] = mapped_column(String)          # STARTS_WITH | ENDS_WITH | EQUAL_TO | CONTAINS | REGEX
    value:        Mapped[str] = mapped_column(String)
    key:          Mapped[str | None] = mapped_column(String, nullable=True)   # header / cookie name
    invert:       Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    admin_state_up: Mapped[bool] = mapped_column(Boolean, default=True, server_default=text("true"))
    created_at:   Mapped[datetime] = mapped_column(DateTime, default=now)


class LBCertificate(Base):
    __tablename__ = "lb_certificates"

    id:               Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    load_balancer_id: Mapped[str] = mapped_column(String, ForeignKey("lb_load_balancers.id"))
    name:             Mapped[str] = mapped_column(String)
    container_id:     Mapped[str | None] = mapped_column(String, nullable=True)     # in key-manager (keys.py); empty: made before 2.0
    stored:           Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))   # this service made the container
    digest:           Mapped[str | None] = mapped_column(String, nullable=True)     # of the file that haproxy loads
    not_after:        Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    dns_names:        Mapped[list | None] = mapped_column(JSON, nullable=True)
    warned:           Mapped[int | None] = mapped_column(Integer, nullable=True)    # the last warning before it expires, in days
    certificate_pem:  Mapped[str | None] = mapped_column(String, nullable=True)     # these two: only without a container
    private_key_pem:  Mapped[str | None] = mapped_column(String, nullable=True)
    created_at:       Mapped[datetime] = mapped_column(DateTime, default=now)


class LBAgentHost(Base):
    __tablename__ = "lb_agent_hosts"

    host:      Mapped[str] = mapped_column(String, primary_key=True)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=now, onupdate=now)
    chassis:   Mapped[str | None] = mapped_column(String, nullable=True)   # what OVN calls it
    standby:   Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))   # it can run a side: a new lb-worker, and keepalived


class LBStatistic(Base):
    """What one node counted for a load balancer, a listener or a member since it was made."""
    __tablename__ = "lb_statistics"

    object_id:          Mapped[str] = mapped_column(String, primary_key=True)
    host:               Mapped[str] = mapped_column(String, primary_key=True)
    load_balancer_id:   Mapped[str] = mapped_column(String, index=True)
    active_connections: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")   # at updated_at; the others only grow
    total_connections:  Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    requests:           Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    errors:             Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    bytes_in:           Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    bytes_out:          Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    updated_at:         Mapped[datetime] = mapped_column(DateTime, default=now)


class CheckPort(Base):
    """The address from which OVN checks the members of an NLB on one subnet. Not the VIP: a member that is checked from the VIP cannot be its client."""
    __tablename__ = "lb_check_ports"
    __table_args__ = (UniqueConstraint("load_balancer_id", "subnet_id", name="uq_lb_check_ports_load_balancer_id_subnet_id"),)

    port_id:          Mapped[str] = mapped_column(String, primary_key=True)
    load_balancer_id: Mapped[str] = mapped_column(String, ForeignKey("lb_load_balancers.id"))
    subnet_id:        Mapped[str] = mapped_column(String)
    address:          Mapped[str] = mapped_column(String)
