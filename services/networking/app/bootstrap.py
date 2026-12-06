from sqlalchemy import select

from . import metadata_port
from .config import DEFAULT_SECURITY_GROUP_ALLOW_ICMP, DEFAULT_SECURITY_GROUP_ALLOW_SSH, log, metadata_mode
from .db import SessionLocal
from .models import Network, Port, Router, RouterInterface, SecurityGroup, SecurityGroupRule, Subnet, now
from .ovn_cli import apply_security_group_acls, ensure_router_port_ra, ensure_security_group_port_group, exempt_metadata_from_nat
from .serializers import get_by_ref, network_mtu


def bootstrap_default_security_group() -> None:
    db = SessionLocal()
    try:
        group = get_by_ref(db, SecurityGroup, "default")
        if not group:
            group = SecurityGroup(name="default", description="Default lab security group", project_id="default")
            db.add(group)
            db.commit()
            db.refresh(group)
        ensure_security_group_port_group(group)

        def ensure_rule(direction: str, protocol: str, port_min: int | None = None, remote_ip_prefix: str | None = None,
                        ethertype: str = "IPv4"):
            existing = db.scalar(
                select(SecurityGroupRule).where(
                    SecurityGroupRule.security_group_id == group.id,
                    SecurityGroupRule.ethertype == ethertype,
                    SecurityGroupRule.direction == direction,
                    SecurityGroupRule.protocol == protocol,
                    SecurityGroupRule.port_min == (str(port_min) if port_min is not None else None),
                    SecurityGroupRule.remote_ip_prefix == remote_ip_prefix,
                )
            )
            if existing:
                return
            db.add(
                SecurityGroupRule(
                    security_group_id=group.id,
                    direction=direction,
                    ethertype=ethertype,
                    protocol=protocol,
                    port_min=str(port_min) if port_min is not None else None,
                    port_max=str(port_min) if port_min is not None else None,
                    remote_ip_prefix=remote_ip_prefix,
                    action="allow",
                )
            )

        # the same rules for both families; a restart adds the IPv6 ones to a default group made before they existed
        for ethertype, anywhere in (("IPv4", "0.0.0.0/0"), ("IPv6", "::/0")):
            ensure_rule("egress", "any", remote_ip_prefix=anywhere, ethertype=ethertype)
            if DEFAULT_SECURITY_GROUP_ALLOW_SSH:
                ensure_rule("ingress", "tcp", 22, anywhere, ethertype)
            if DEFAULT_SECURITY_GROUP_ALLOW_ICMP:
                ensure_rule("ingress", "icmp", remote_ip_prefix=anywhere, ethertype=ethertype)
        group.updated_at = now()
        db.commit()
        db.refresh(group)
        apply_security_group_acls(db, group)
    finally:
        db.close()


def bootstrap_router_advertisements() -> None:
    """Router ports on IPv6 subnets that were made before routers sent advertisements get them now. Setting the same
    values again at every start is harmless, and every networking-api instance does it."""
    db = SessionLocal()
    try:
        for iface, subnet in db.execute(select(RouterInterface, Subnet).join(Subnet, Subnet.id == RouterInterface.subnet_id).where(Subnet.ip_version == 6)).all():
            ensure_router_port_ra(iface.router_port_name, subnet, network_mtu(db.get(Network, subnet.network_id)))
    finally:
        db.close()


def bootstrap_metadata_nat_exemption() -> None:
    """NAT rows made before the metadata address was exempted from NAT get it now (same value every start, harmless,
    and every networking-api instance does it)."""
    db = SessionLocal()
    try:
        for router in db.scalars(select(Router)).all():
            exempt_metadata_from_nat(router.ovn_name)
    finally:
        db.close()


def bootstrap_metadata_ports() -> None:
    """localport: networks made before (or whose metadata port failed) get it now. router: the DHCP route to a metadata
    port is taken away again, the ports stay until their subnet goes. Every networking-api instance does it; again is
    harmless, and one network that fails does not stop the others."""
    db = SessionLocal()
    try:
        if metadata_mode() == "localport":
            for network in db.scalars(select(Network)).all():
                try:
                    metadata_port.ensure_metadata_port(db, network)
                except Exception as exc:
                    db.rollback()
                    log.warning("metadata port for network %s not made: %s", network.id, exc)
            return
        for port in db.scalars(select(Port).where(Port.device_owner == metadata_port.META_OWNER)).all():
            subnet = db.get(Subnet, port.subnet_id) if port.subnet_id else None
            if subnet is not None:
                metadata_port.clear_route(subnet)
    finally:
        db.close()
