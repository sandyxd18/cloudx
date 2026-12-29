"""Which subnets of a router go out through its gateway address (snat), and keeping the router's snat rows in step."""
import ipaddress

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ovn_cli
from .ipam import router_external_ip
from .models import AddressScope, FloatingIP, Network, Router, RouterInterface, Subnet, SubnetPool
from .serializers import _network_address_scopes


def _routable(db: Session, subnet: Subnet, gateway_scope: str | None) -> bool:
    """Whether the outside takes the subnet's own addresses: its pool is in the gateway network's address scope and belongs
    to the scope's project. Another project may put a pool in a shared scope, but not decide which addresses the outside sees."""
    pool = db.get(SubnetPool, subnet.subnetpool_id) if gateway_scope and subnet.subnetpool_id else None
    if not pool or pool.address_scope_id != gateway_scope:
        return False
    return pool.project_id == db.get(AddressScope, gateway_scope).project_id


def snat_cidrs(db: Session, router: Router) -> tuple[set[str], set[str]]:
    """The IPv4 CIDRs of the router's interfaces: (those that need an snat row, those that must not have one)."""
    network = db.get(Network, router.external_network_id) if router.external_network_id else None
    gateway_scope = _network_address_scopes(db, network)[4] if network else None
    needed, others = set(), set()
    for iface in db.scalars(select(RouterInterface).where(RouterInterface.router_id == router.id)):
        cidr = ipaddress.ip_interface(iface.ip_address).network
        if cidr.version == 4:
            routable = network is None or _routable(db, db.get(Subnet, iface.subnet_id), gateway_scope)
            (others if routable else needed).add(str(cidr))
    return needed, others


def sync_snat(db: Session, router: Router) -> None:
    """Make the snat rows of a router with a gateway those its interfaces need (after the database has the change)."""
    if not router.external_network_id:
        return
    needed, others = snat_cidrs(db, router)
    for cidr in sorted(others):
        ovn_cli.ovn("--if-exists", "lr-nat-del", router.ovn_name, "snat", cidr, check=False)
    address = router_external_ip(db, router) if needed else None
    for cidr in sorted(needed):
        ovn_cli.ovn("--may-exist", "lr-nat-add", router.ovn_name, "snat", address, cidr, check=False)
    if needed:
        ovn_cli.exempt_metadata_from_nat(router.ovn_name)


def announce(db: Session, router: Router) -> None:
    """Let OVN tell the external network that the router has these floating IPs now (gratuitous ARP). Without that, whoever knew an
    address from another router keeps sending there until their ARP entry ends, which can take hours. Not OVN's own list ("router"):
    it has the private addresses of load balancers too."""
    db.flush()
    lrp, lsp = ovn_cli.router_external_port_names(router.ovn_name)
    addresses = sorted(a for a in db.scalars(select(FloatingIP.floating_ip).where(FloatingIP.router_id == router.id)) if a)
    mac = ovn_cli.ovn("--if-exists", "get", "logical_router_port", lrp, "mac", check=False).strip('"') if addresses else ""
    if mac:
        ovn_cli.ovn("--if-exists", "set", "logical_switch_port", lsp, f'options:nat-addresses="{mac} {" ".join(addresses)}"', check=False)
    else:
        ovn_cli.ovn("--if-exists", "remove", "logical_switch_port", lsp, "options", "nat-addresses", check=False)


def sync_snat_of_gateways_on(db: Session, network: Network) -> None:
    """After a subnet of an external network was made or deleted: the network's address scope may be another one now."""
    if network.external:
        for router in db.scalars(select(Router).where(Router.external_network_id == network.id)).all():
            sync_snat(db, router)
