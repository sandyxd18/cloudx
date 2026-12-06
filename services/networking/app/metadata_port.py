"""The metadata ports of a network (metadata_mode = localport).

Every IPv4 subnet with DHCP gets one OVN `localport`, `meta-<subnet id>`, with an address of that subnet (ports made by
the first release are named `meta-<network id>` and go on serving their subnet). A localport exists on every chassis and
its traffic never leaves the node: cloudx-metadata-agent on each compute node plugs the ports of a network into one
namespace and answers 169.254.169.254 there. Each subnet's DHCP row carries the route to its own port (option 121, which
must also hold the default route: a client that gets option 121 ignores option 3).
"""
from sqlalchemy import select

from . import ovn_cli
from .config import METADATA_LINK_LOCAL
from .ipam import allocate_fixed_ip
from .models import Network, Port, Subnet, mac

META_OWNER = "network:distributed"


def meta_name(subnet_id: str) -> str:
    return f"meta-{subnet_id}"


def metadata_route(meta_ip: str, gateway: str | None) -> str:
    routes = [f"{METADATA_LINK_LOCAL}/32,{meta_ip}"] + ([f"0.0.0.0/0,{gateway}"] if gateway else [])
    return "{" + ", ".join(routes) + "}"


def _dhcp_id(subnet: Subnet) -> str | None:
    return subnet.ovn_dhcp_options_uuid or subnet.dhcp_options_id


def metadata_subnets(db, network: Network) -> list[Subnet]:
    """The subnets that get a metadata port: IPv4 with a DHCP row, also segment-bound ones; none on external networks."""
    if network.external:
        return []
    return list(db.scalars(select(Subnet).where(
        Subnet.network_id == network.id, Subnet.ip_version == 4, Subnet.enable_dhcp.is_(True),
        (Subnet.ovn_dhcp_options_uuid.is_not(None)) | (Subnet.dhcp_options_id.is_not(None))).order_by(Subnet.created_at)))


def find_metadata_port(db, subnet_id: str) -> Port | None:
    return db.scalar(select(Port).where(Port.subnet_id == subnet_id, Port.device_owner == META_OWNER))


def metadata_ports(db, network_id: str) -> list[Port]:
    return list(db.scalars(select(Port).where(Port.network_id == network_id, Port.device_owner == META_OWNER)))


def set_route(subnet: Subnet, meta_ip: str) -> None:
    route = metadata_route(meta_ip, subnet.gateway_ip or subnet.gateway or None)
    ovn_cli.ovn("set", "DHCP_Options", _dhcp_id(subnet), f'options:classless_static_route="{route}"')


def clear_route(subnet: Subnet) -> None:
    if _dhcp_id(subnet):
        ovn_cli.ovn("remove", "DHCP_Options", _dhcp_id(subnet), "options", "classless_static_route", check=False)


def ensure_metadata_port(db, network: Network, subnet: Subnet) -> Port:
    """Make the subnet's metadata port and its DHCP route when they are missing; again is harmless."""
    port = find_metadata_port(db, subnet.id)
    if port is None:
        address = allocate_fixed_ip(db, subnet)   # holds the subnet's lock until the commit: look again under it,
        port = find_metadata_port(db, subnet.id)   # another networking-api instance may have made it meanwhile
    if port is None:
        name = meta_name(subnet.id)
        port = Port(name=name, logical_port_name=name, network_id=network.id, subnet_id=subnet.id, mac_address=mac(),
                    ip_address=address, fixed_ip=address, logical_switch_name=network.ovn_name,
                    device_id=f"ovnmeta-{network.id}", device_owner=META_OWNER, port_security_enabled=False,
                    project_id=network.project_id)
        db.add(port)
        db.commit()
        db.refresh(port)
    ovn_cli.ovn("--may-exist", "lsp-add", network.ovn_name, port.ovn_name)
    ovn_cli.ovn("lsp-set-type", port.ovn_name, "localport")
    ovn_cli.ovn("lsp-set-addresses", port.ovn_name, f"{port.mac_address} {port.ip_address}")
    ovn_cli.ovn("set", "logical_switch_port", port.ovn_name, "external_ids:cloudx=true",
                f"external_ids:device_owner={META_OWNER}")
    set_route(subnet, port.ip_address)
    return port


def ensure_metadata_ports(db, network: Network) -> list[Port]:
    """The metadata port of every subnet of the network that should have one."""
    return [ensure_metadata_port(db, network, subnet) for subnet in metadata_subnets(db, network)]


def remove_metadata_port(db, subnet: Subnet) -> None:
    """Remove the subnet's metadata port and the route to it."""
    port = find_metadata_port(db, subnet.id)
    if port is None:
        return
    clear_route(subnet)
    ovn_cli.ovn("--if-exists", "lsp-del", port.ovn_name)
    db.delete(port)
    db.commit()
