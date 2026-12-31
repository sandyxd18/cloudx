from sqlalchemy import select

from . import metadata_port
from .config import DEFAULT_SECURITY_GROUP_ALLOW_ICMP, DEFAULT_SECURITY_GROUP_ALLOW_SSH, log, metadata_mode
from .db import SessionLocal
from .ipam import routers_for_port
from .models import FloatingIP, Network, Port, Router, RouterInterface, SecurityGroup, SecurityGroupRule, Subnet, now
from . import ovn_cli, port_forwards
from .ovn_cli import apply_security_group_acls, ensure_router_port_ra, ensure_security_group_port_group, exempt_metadata_from_nat
from .router_nat import announce, snat_cidrs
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


def bootstrap_orphan_snat() -> None:
    """Removes the snat rows a router should not have: those none of its interfaces accounts for (before 2026-12 removing
    an interface or clearing the gateway left them) and those of subnets in the gateway network's address scope, which go
    out with their own addresses. Only routers make snat rows. Every networking-api instance does it at start."""
    db = SessionLocal()
    try:
        for router in db.scalars(select(Router)).all():
            wanted = snat_cidrs(db, router)[0]
            for logical_ip in ovn_cli.router_snat_logical_ips(router.ovn_name):
                if logical_ip not in wanted:
                    ovn_cli.ovn("--if-exists", "lr-nat-del", router.ovn_name, "snat", logical_ip, check=False)
                    print(f"removed snat row {logical_ip} of router {router.name}", flush=True)
    finally:
        db.close()


def bootstrap_announcements() -> None:
    """Routers with floating IPs of before (2026-12) do not tell their external network about them yet."""
    with SessionLocal() as db:
        for router in db.scalars(select(Router).where(Router.id.in_(select(FloatingIP.router_id)))).all():
            announce(db, router)


def bootstrap_port_forwardings() -> None:
    with SessionLocal() as db:
        port_forwards.repair(db)


def report_misplaced_floating_ips() -> None:
    """Name the floating IPs on another project's port, or on a router that does not serve their port: before 2026-12 an
    association checked neither. Nothing is changed, because an administrator may have made the first kind on purpose."""
    db = SessionLocal()
    try:
        for fip in db.scalars(select(FloatingIP).where(FloatingIP.port_id.is_not(None), FloatingIP.router_id.is_not(None))).all():
            port = db.get(Port, fip.port_id)
            if not port or not (port.fixed_ip or port.ip_address):
                continue
            if port.project_id and fip.project_id and port.project_id != fip.project_id:
                log.warning("floating IP %s (%s) of project %s is on port %s of another project (%s); disassociate it if that was not intended",
                            fip.floating_ip, fip.id, fip.project_id, port.id, port.project_id)
            elif fip.router_id not in {r.id for r in routers_for_port(db, port, fip.external_network_id)}:
                log.warning("floating IP %s (%s) goes through router %s, which does not serve its port %s; associate it again",
                            fip.floating_ip, fip.id, fip.router_id, port.id)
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
                    metadata_port.ensure_metadata_ports(db, network)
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
