"""Port forwarding: ports of a floating IP that no server has for itself, each to a port of some server of the project.

OVN gets one load balancer for each floating IP and protocol (`pf-<floating ip id>-tcp`), always written whole: on the router that leads
to the servers, and on their switches, so that a neighbour reaches the server at the same address. The floating IP then belongs to that
router, like one with a server: the external network is told where it is, and the router keeps its gateway."""
import ipaddress
import logging

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ovn_cli
from .access import require_owned
from .ipam import find_router_for_fip, routers_for_port
from .models import FloatingIP, Network, Port, PortForwarding, Router, Subnet
from .router_nat import announce

log = logging.getLogger("networking-api")
PROTOCOLS = ("tcp", "udp")


def rules(db: Session, fip: FloatingIP) -> list[PortForwarding]:
    return list(db.scalars(select(PortForwarding).where(PortForwarding.floatingip_id == fip.id).order_by(PortForwarding.created_at))) if fip.id else []


def locked(db: Session, fip: FloatingIP) -> FloatingIP:
    """The load balancer is written whole, so two changes of one floating IP go one after the other."""
    return db.scalar(select(FloatingIP).where(FloatingIP.id == fip.id).with_for_update().execution_options(populate_existing=True))


def _with_address(db: Session, project_id: str | None, address: str) -> Port:
    """The port of the project with this address. Networks may use the same addresses: those behind a router go first."""
    found = list(db.scalars(select(Port).where(Port.fixed_ip == address, Port.project_id == project_id)))
    found = [p for p in found if routers_for_port(db, p, None)] or found
    if not found:
        raise HTTPException(status_code=404, detail=f"no port of the project has the address {address}")
    if len(found) > 1:
        raise HTTPException(status_code=409, detail=f"more than one port has the address {address}; give internal_port_id")
    return found[0]


def destination(db: Session, current: dict, fip: FloatingIP, port_id: str | None, address: str | None) -> Port:
    if not port_id:
        return _with_address(db, fip.project_id, address)
    port = require_owned(current, db, Port, port_id, "port")
    if not port.fixed_ip or ipaddress.ip_address(port.fixed_ip).version != 4:
        raise HTTPException(status_code=400, detail="the port has no IPv4 address")
    if address and address != port.fixed_ip:
        raise HTTPException(status_code=400, detail=f"the port has the address {port.fixed_ip}, not {address}")
    return port


def router_to(db: Session, current: dict, fip: FloatingIP, port: Port) -> Router:
    """One router has the floating IP, so all its rules go through that one."""
    return find_router_for_fip(db, current, port, fip.external_network_id, fip.router_id)


def sync(db: Session, fip: FloatingIP, router: Router | None) -> None:
    """Make OVN, and the state of the floating IP, what its rules say. Raises when OVN refuses: the caller has not committed yet."""
    db.flush()
    live = [(r, p) for r in rules(db, fip) if r.internal_port_id and (p := db.get(Port, r.internal_port_id))] if router else []
    steps = []
    for protocol in PROTOCOLS:
        steps += ["--", "--if-exists", "lb-del", f"pf-{fip.id}-{protocol}"]
        mine = [(r, p) for r, p in live if r.protocol == protocol]
        if not mine:
            continue
        vips = ",".join(f'"{fip.floating_ip}:{r.external_port}"="{r.internal_ip_address}:{r.internal_port}"' for r, _ in mine)
        steps += ["--", f"--id=@{protocol}", "create", "load_balancer", f"name=pf-{fip.id}-{protocol}", f"protocol={protocol}", f"vips={{{vips}}}"]
        for table, name in [("logical_router", router.ovn_name),
                            *(("logical_switch", n) for n in sorted({db.get(Network, p.network_id).ovn_name for _, p in mine}))]:
            steps += ["--", "add", table, name, "load_balancer", f"@{protocol}"]
    ovn_cli.ovn(*steps[1:])
    before = db.get(Router, fip.router_id) if fip.router_id else None
    fip.router_id, fip.status = (router.id, "ACTIVE") if live else (None, "DOWN")
    if now := router if live else before:
        announce(db, now)


def drop(db: Session, fip: FloatingIP) -> None:
    """The floating IP goes."""
    if gone := rules(db, fip):
        for rule in gone:
            db.delete(rule)
        sync(db, fip, None)


def forget_port(db: Session, port: Port) -> None:
    """A server's port goes: so do the rules that lead to it."""
    mine = list(db.scalars(select(PortForwarding).where(PortForwarding.internal_port_id == port.id)))
    for fip_id in sorted({r.floatingip_id for r in mine}):
        fip = locked(db, db.get(FloatingIP, fip_id))
        for rule in mine:
            if rule.floatingip_id == fip_id:
                db.delete(rule)
        sync(db, fip, db.get(Router, fip.router_id) if fip.router_id else None)


def leading_through(db: Session, router: Router, subnet: Subnet) -> bool:
    """Does a rule need this router's interface on the subnet?"""
    ports = db.scalars(select(Port).join(PortForwarding, PortForwarding.internal_port_id == Port.id)
                       .join(FloatingIP, FloatingIP.id == PortForwarding.floatingip_id)
                       .where(FloatingIP.router_id == router.id, Port.network_id == subnet.network_id))
    inside = ipaddress.ip_network(subnet.cidr, strict=False)
    return any(ipaddress.ip_address(p.fixed_ip) in inside for p in ports if p.fixed_ip)


def repair(db: Session) -> None:
    """At start: OVN has every rule. Up to 1.0 a rule was only stored, without its port, and reached OVN never."""
    for fip_id in db.scalars(select(PortForwarding.floatingip_id).distinct()).all():
        try:
            fip, router = locked(db, db.get(FloatingIP, fip_id)), None
            if fip.port_id:
                log.warning("floating IP %s has a server and port forwarding rules, which do nothing: delete one of the two", fip.floating_ip)
                db.rollback()
                continue
            for rule in rules(db, fip):
                try:
                    port = db.get(Port, rule.internal_port_id) if rule.internal_port_id else _with_address(db, fip.project_id, rule.internal_ip_address)
                    router = router or (db.get(Router, fip.router_id) if fip.router_id else None) or next(iter(routers_for_port(db, port, fip.external_network_id)), None)
                    rule.internal_port_id = port.id if port else None
                except HTTPException as exc:
                    log.warning("port forwarding %s:%s of floating IP %s leads nowhere: %s", rule.protocol, rule.external_port, fip.floating_ip, exc.detail)
            sync(db, fip, router)
            db.commit()
        except Exception as exc:
            db.rollback()
            log.warning("port forwarding of floating IP %s not repaired: %s", fip_id, exc)
