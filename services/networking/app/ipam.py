import ipaddress
import re

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from .access import require_owned, scope
from .models import BGPSpeaker, FloatingIP, Network, Port, Router, RouterInterface, Subnet, VPNGateway
from .schemas import FloatingIPAssociateIn


def subnet_ip_with_prefix(subnet: Subnet) -> str:
    net = ipaddress.ip_network(subnet.cidr, strict=False)
    return f"{subnet.gateway_ip or subnet.gateway}/{net.prefixlen}"

def subnet_dns(subnet: Subnet) -> list[str]:
    if not subnet.dns_nameservers:
        return []
    return [item.strip() for item in subnet.dns_nameservers.split(",") if item.strip()]

def parse_id_list(value: str | None) -> list[str]:
    if not value:
        return []
    return [item for item in value.split(",") if item]

def format_id_list(values: list[str]) -> str | None:
    return ",".join(values) if values else None

def _host_range(network):
    """First and last usable address, like ipaddress's hosts() but without enumerating them.

    list(network.hosts()) is 2**64 addresses for an IPv6 /64 (and 16 million for an IPv4 /8): it never returns.
    Returns None when the network has no usable address.
    """
    first, last = network.network_address, network.broadcast_address
    if network.version == 4:
        if network.prefixlen < 31:           # /31 and /32 have no network/broadcast address to skip
            first, last = first + 1, last - 1
    elif network.prefixlen < 127:            # IPv6: only the subnet-router anycast address (network address) is skipped
        first = first + 1
    return (first, last) if first <= last else None


def allocation_bounds(subnet: Subnet) -> tuple[ipaddress.IPv4Address | ipaddress.IPv6Address, ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Return (start, end) IP allocation bounds for an IPv4 or IPv6 subnet."""
    network = ipaddress.ip_network(subnet.cidr, strict=False)
    usable = _host_range(network)
    if usable is None:
        raise HTTPException(status_code=400, detail=f"subnet '{subnet.name}' has no usable host addresses")
    first, last = usable

    if network.version == 6:
        start = ipaddress.ip_address(subnet.allocation_start) if subnet.allocation_start else first
    else:
        # IPv4: the first usable address is conventionally the gateway, so allocation starts at the second
        start = ipaddress.ip_address(subnet.allocation_start) if subnet.allocation_start else (first + 1 if last > first else first)
    end = ipaddress.ip_address(subnet.allocation_end) if subnet.allocation_end else last

    if start not in network or end not in network or start > end:
        raise HTTPException(status_code=400, detail="invalid allocation range for subnet")
    return start, end

def allocation_bounds_for_network(cidr_value: str, gateway_value: str | None, start_value: str | None, end_value: str | None) -> tuple[str, str]:
    network = ipaddress.ip_network(cidr_value, strict=False)
    usable = _host_range(network)
    if usable is None:
        raise HTTPException(status_code=400, detail=f"network {cidr_value} has no usable addresses")
    first, last = usable
    gateway_ip = ipaddress.ip_address(gateway_value) if gateway_value else first
    if start_value:
        start = ipaddress.ip_address(start_value)
    elif first != gateway_ip:
        start = first
    else:
        start = first + 1 if first + 1 <= last else None   # the first usable address that is not the gateway
    end = ipaddress.ip_address(end_value) if end_value else last
    if start is None:
        raise HTTPException(status_code=400, detail="no usable allocation start")
    if gateway_ip not in network or start not in network or end not in network or start > end:
        raise HTTPException(status_code=400, detail="invalid allocation range")
    return str(start), str(end)

def _external_pool(db: Session, network: Network) -> tuple[Subnet | None, str, str, str | None]:
    """The external network's first subnet, and the bounds and upstream gateway of its pool."""
    subnet = db.scalar(
        select(Subnet).where(Subnet.network_id == network.id).order_by(Subnet.created_at)
    )
    cidr = (subnet.cidr if subnet and subnet.cidr else None) or network.provider_cidr
    if not cidr:
        raise HTTPException(status_code=400, detail="external network has no provider_cidr or subnet")
    gw = (subnet.gateway_ip if subnet and subnet.gateway_ip else None) or (subnet.gateway if subnet and subnet.gateway else None) or network.gateway_ip
    start = (subnet.allocation_start if subnet and subnet.allocation_start else None) or network.allocation_start
    end = (subnet.allocation_end if subnet and subnet.allocation_end else None) or network.allocation_end
    start, end = allocation_bounds_for_network(cidr, gw, start, end)
    return subnet, start, end, gw


def shared_router_ip(db: Session, network: Network) -> str | None:
    """The address every router took on this network before routers got their own: just below the subnet's pool, or
    with no pool the upstream gateway address (a single-node setup where the router stands in for it)."""
    sub = db.scalar(select(Subnet).where(Subnet.network_id == network.id))
    if sub and sub.allocation_start:
        return str(ipaddress.ip_address(sub.allocation_start) - 1)
    return network.gateway_ip


def has_pool(db: Session, network: Network) -> bool:
    return bool(db.scalar(select(Subnet.id).where(Subnet.network_id == network.id, Subnet.allocation_start.is_not(None)).limit(1)))


def router_external_ip(db: Session, router: Router) -> str | None:
    """The router's address on its external network; routers whose gateway an older release set have none stored and
    keep the shared one."""
    if not router.external_network_id:
        return None
    if router.external_ip:
        return router.external_ip
    network = db.get(Network, router.external_network_id)
    return shared_router_ip(db, network) if network else None


def external_addresses_in_use(db: Session, network: Network) -> set[str]:
    """Addresses held on an external network: ports, floating IPs, router gateways, VPN gateways and BGP speakers."""
    used = {ip for ip in db.scalars(select(FloatingIP.floating_ip)).all() if ip}
    used.update(ip for ip in db.scalars(select(FloatingIP.floating_ip_address)).all() if ip)
    for r in db.scalars(select(Router).where(Router.external_network_id == network.id)).all():
        ip = router_external_ip(db, r)
        if ip:
            used.add(ip)
    for row in db.execute(select(Port.fixed_ip, Port.ip_address).where(Port.network_id == network.id)).all():
        used.update(ip for ip in row if ip)
    for model in (VPNGateway, BGPSpeaker):
        used.update(ip for ip in db.scalars(select(model.outer_ip).where(model.outer_network_id == network.id)).all() if ip)
    return used


def lock_external_network(db: Session, network: Network) -> None:
    """Serialize address allocation on one external network across gunicorn workers and controllers (ports, floating IPs, router
    gateways, VPN gateways, BGP speakers): without it two requests at once read the same free address. Released at the
    caller's commit or rollback, so the row holding the address must be added before that."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"external:{network.id}"})


def check_external_address(db: Session, network: Network, address: str) -> str:
    """An address asked for by hand: it must be in the external network and held by nothing else."""
    lock_external_network(db, network)
    subnet, _, _, gw = _external_pool(db, network)
    cidr = (subnet.cidr if subnet and subnet.cidr else None) or network.provider_cidr
    try:
        inside = ipaddress.ip_address(address) in ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        inside = False
    if not inside:
        raise HTTPException(status_code=400, detail=f"{address} is not an address of external network '{network.name}'")
    if address == gw or address in external_addresses_in_use(db, network):
        raise HTTPException(status_code=409, detail=f"{address} is already in use on external network '{network.name}'")
    return address


def allocate_external_ip(db: Session, network: Network, what: str = "floating IPs") -> str:
    """The first free address of the external network's pool; floating IPs and router gateways take theirs here."""
    lock_external_network(db, network)
    _, start, end, gw = _external_pool(db, network)
    current, end_ip = ipaddress.ip_address(start), ipaddress.ip_address(end)
    used = {ipaddress.ip_address(ip) for ip in external_addresses_in_use(db, network)}
    while current <= end_ip:
        if str(current) != gw and current not in used:
            return str(current)
        current += 1
    raise HTTPException(status_code=409, detail=f"no available {what} in external network '{network.name}'")


def allocate_floating_ip(db: Session, network: Network) -> str:
    return allocate_external_ip(db, network)

def _port_subnet_ids(db: Session, port: Port) -> list[str]:
    """The subnet of the port's fixed IP; an old port without a subnet_id is placed by its address."""
    if port.subnet_id:
        return [port.subnet_id]
    address = ipaddress.ip_address(port.fixed_ip or port.ip_address)
    subnets = db.scalars(select(Subnet).where(Subnet.network_id == port.network_id)).all()
    return [s.id for s in subnets if address in ipaddress.ip_network(s.cidr, strict=False)]


def routers_for_port(db: Session, port: Port, external_network_id: str | None) -> list[Router]:
    """The routers a floating IP of that external network can reach the port through: an interface on the port's subnet
    and the gateway on the external network (any gateway for an old floating IP that names no network), oldest first."""
    q = select(Router).join(RouterInterface, RouterInterface.router_id == Router.id).where(
        RouterInterface.subnet_id.in_(_port_subnet_ids(db, port)), Router.external_network_id.is_not(None))
    if external_network_id:
        q = q.where(Router.external_network_id == external_network_id)
    return list(db.scalars(q.order_by(Router.created_at)).unique())


def find_router_for_fip(db: Session, current: dict, port: Port, external_network_id: str | None, router_ref: str | None = None) -> Router:
    """The router for the floating IP's NAT row. It may belong to another project only when it already serves the port's
    subnet (a shared network); a router that does not join the two would get a row that does nothing."""
    fitting = routers_for_port(db, port, external_network_id)
    mine = [r for r in fitting if r.project_id == current.get("project_id")]
    if router_ref:
        for router in (*mine, *fitting):
            if router_ref in (router.id, router.name):
                return router
        named = require_owned(current, db, Router, router_ref, "router")
        raise HTTPException(status_code=409, detail=f"router '{named.name}' does not connect the port's subnet to the floating IP's external network")
    if not fitting:
        raise HTTPException(status_code=409, detail="no router connects the port's subnet to the floating IP's external network; "
                                                    "add a router interface on the subnet and set the router's gateway first")
    return (mine or fitting)[0]


def resolve_association_port(db: Session, current: dict, payload: FloatingIPAssociateIn) -> Port:
    """The port named by the caller, among those the caller can see: another project's looks as if it did not exist."""
    if payload.port:
        return require_owned(current, db, Port, payload.port, "port")
    if not payload.server:
        raise HTTPException(status_code=400, detail="floating IP association requires --server or --port")
    seen = scope(select(Port), Port, current).order_by(Port.keep, Port.created_at)   # one made for the server, before one that it was given
    port = db.scalar(seen.where(Port.device_id == payload.server))
    if port:
        return port
    # A server's name: compute-api names its first port "{server name}-{server id[:8]}-port"
    pattern = re.compile(re.escape(payload.server) + r"-[0-9a-f]{8}-port")
    named = [p for p in db.scalars(seen.where(Port.device_owner.like("compute:%"), Port.name.startswith(f"{payload.server}-", autoescape=True)))
             if pattern.fullmatch(p.name)]
    named = [p for p in named if p.project_id == current.get("project_id")] or named   # server names are unique in a project only
    if not named:
        raise HTTPException(status_code=404, detail=f"port for server '{payload.server}' not found")
    if len({p.device_id for p in named}) > 1:
        raise HTTPException(status_code=409, detail=f"more than one server is named '{payload.server}'; use the server's id")
    return named[0]

def _used_addresses(db: Session, subnet: Subnet, network) -> set:
    if network.version == 6:
        # A dual-stack port keeps its IPv6 address in ipv6_address while subnet_id points at its IPv4 subnet, so an
        # IPv6 subnet is matched by network and range instead of by subnet_id.
        rows = db.execute(
            select(Port.ipv6_address, Port.fixed_ip, Port.ip_address).where(Port.network_id == subnet.network_id)
        ).all()
        used = set()
        for value in (v for row in rows for v in row if v):
            try:
                address = ipaddress.ip_address(value)
            except ValueError:
                continue
            if address in network:
                used.add(address)
        return used
    used = {
        ipaddress.ip_address(ip)
        for ip in db.scalars(select(Port.fixed_ip).where(Port.subnet_id == subnet.id, Port.fixed_ip.is_not(None))).all()
    }
    used.update(
        ipaddress.ip_address(ip)
        for ip in db.scalars(select(Port.ip_address).where(Port.subnet_id == subnet.id, Port.ip_address.is_not(None))).all()
    )
    return used


def _lock_subnet(db: Session, subnet: Subnet) -> None:
    if db.get_bind().dialect.name == "postgresql":
        # Serialize allocation per subnet across gunicorn workers; released at the caller's commit/rollback.
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": subnet.id})


def allocate_fixed_ip(db: Session, subnet: Subnet, requested: str | None = None) -> str:
    _lock_subnet(db, subnet)
    network = ipaddress.ip_network(subnet.cidr, strict=False)
    gateway_str = subnet.gateway_ip or subnet.gateway
    gateway_ip = ipaddress.ip_address(gateway_str) if gateway_str else None
    used = _used_addresses(db, subnet, network)
    owner = db.get(Network, subnet.network_id)
    if owner and owner.external and network.version == 4:
        # every project sees this network: without this a port could take the floating IP of another one
        lock_external_network(db, owner)
        used |= {ipaddress.ip_address(ip) for ip in external_addresses_in_use(db, owner)}
    if requested:
        try:
            candidate = ipaddress.ip_address(requested)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"requested IP {requested} is not an IP address") from None
        if candidate not in network:
            raise HTTPException(status_code=400, detail=f"requested IP {requested} is outside subnet {subnet.cidr}")
        if (gateway_ip and candidate == gateway_ip) or candidate in used:
            raise HTTPException(status_code=409, detail=f"requested IP {requested} is not available")
        return str(candidate)
    start, end = allocation_bounds(subnet)
    current = start
    while current <= end:
        if (gateway_ip is None or current != gateway_ip) and current not in used:
            return str(current)
        current += 1
    raise HTTPException(status_code=409, detail=f"no available IP addresses in subnet '{subnet.name}'")


# ── EUI-64 ─────────────────────────────────────────────────────────────────────
# On a subnet where the guest builds its own address from the advertised prefix, it makes the modified EUI-64 address
# of its MAC (Ubuntu 24.04 and CirrOS both did on the lab). CloudX allocates that same address, so the port, the server
# record, the OVN addresses and the guest agree on one address instead of two.

AUTO_ADDRESS_MODES = ("slaac", "dhcpv6-stateless")


def uses_eui64(subnet: Subnet) -> bool:
    """A subnet whose guests build their own address. It needs a /64: the interface id is 64 bits."""
    return (subnet.ip_version == 6 and subnet.ipv6_address_mode in AUTO_ADDRESS_MODES
            and ipaddress.ip_network(subnet.cidr, strict=False).prefixlen == 64)


def eui64_address(cidr: str, mac: str) -> str:
    """The prefix of `cidr` with the modified EUI-64 interface id of `mac` (RFC 4291 appendix A)."""
    octets = [int(part, 16) for part in mac.split(":")]
    interface_id = bytes([octets[0] ^ 0x02, *octets[1:3], 0xFF, 0xFE, *octets[3:]])
    prefix = int(ipaddress.ip_network(cidr, strict=False).network_address)
    return str(ipaddress.ip_address(prefix | int.from_bytes(interface_id, "big")))


def allocate_eui64_address(db: Session, subnet: Subnet, port_mac: str, new_mac, tries: int = 8) -> tuple[str, str]:
    """(mac, address): the EUI-64 address of `port_mac`. When it is taken, or is the gateway, the port gets a new MAC
    from `new_mac()` instead (a random MAC makes this a one-in-2**40 event), up to `tries` times."""
    _lock_subnet(db, subnet)
    network = ipaddress.ip_network(subnet.cidr, strict=False)
    gateway = subnet.gateway_ip or subnet.gateway
    gateway_ip = ipaddress.ip_address(gateway) if gateway else None
    used = _used_addresses(db, subnet, network)
    for attempt in range(tries):
        if attempt:
            port_mac = new_mac()
        candidate = ipaddress.ip_address(eui64_address(subnet.cidr, port_mac))
        if candidate not in used and candidate != gateway_ip:
            return port_mac, str(candidate)
    raise HTTPException(status_code=409, detail=f"no free EUI-64 address in subnet '{subnet.name}'")
