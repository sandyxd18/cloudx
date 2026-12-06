"""The metadata port of a network (metadata_mode = localport).

Every network with an IPv4 subnet that has DHCP gets one OVN `localport`, `meta-<network id>`, with an address of that
subnet. A localport exists on every chassis and its traffic never leaves the node: cloudx-metadata-agent on each compute
node plugs it into a namespace and answers 169.254.169.254 there. The subnet's DHCP row carries the route to it
(option 121, which must also hold the default route: a client that gets option 121 ignores option 3).
"""
from sqlalchemy import select

from . import ovn_cli, routed
from .config import METADATA_LINK_LOCAL, log
from .ipam import allocate_fixed_ip
from .models import Network, Port, Subnet, mac

META_OWNER = "network:distributed"


def meta_name(network_id: str) -> str:
    return f"meta-{network_id}"


def metadata_route(meta_ip: str, gateway: str | None) -> str:
    routes = [f"{METADATA_LINK_LOCAL}/32,{meta_ip}"] + ([f"0.0.0.0/0,{gateway}"] if gateway else [])
    return "{" + ", ".join(routes) + "}"


def _dhcp_id(subnet: Subnet) -> str | None:
    return subnet.ovn_dhcp_options_uuid or subnet.dhcp_options_id


def metadata_subnet(db, network: Network) -> Subnet | None:
    """The subnet that holds the metadata port: the network's first IPv4 subnet with a DHCP row. External networks and
    routed networks (segment-bound subnets, one address per segment would be needed) have none."""
    if network.external or routed.bound_subnets(db, network.id):
        return None
    return db.scalar(select(Subnet).where(Subnet.network_id == network.id, Subnet.ip_version == 4,
                                          Subnet.enable_dhcp.is_(True)).order_by(Subnet.created_at)
                     .where((Subnet.ovn_dhcp_options_uuid.is_not(None)) | (Subnet.dhcp_options_id.is_not(None))))


def find_metadata_port(db, network_id: str) -> Port | None:
    return db.scalar(select(Port).where(Port.network_id == network_id, Port.device_owner == META_OWNER))


def set_route(subnet: Subnet, meta_ip: str) -> None:
    route = metadata_route(meta_ip, subnet.gateway_ip or subnet.gateway or None)
    ovn_cli.ovn("set", "DHCP_Options", _dhcp_id(subnet), f'options:classless_static_route="{route}"')


def clear_route(subnet: Subnet) -> None:
    if _dhcp_id(subnet):
        ovn_cli.ovn("remove", "DHCP_Options", _dhcp_id(subnet), "options", "classless_static_route", check=False)


def ensure_metadata_port(db, network: Network) -> Port | None:
    """Make the network's metadata port and its DHCP route when they are missing; again is harmless."""
    subnet = metadata_subnet(db, network)
    if subnet is None:
        return None
    port = find_metadata_port(db, network.id)
    if port is None:
        name = meta_name(network.id)
        address = allocate_fixed_ip(db, subnet)   # holds the subnet's lock until the commit: look again under it,
        port = find_metadata_port(db, network.id)  # another networking-api instance may have made it meanwhile
    if port is None:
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
    if port.subnet_id != subnet.id:
        log.warning("metadata port %s is not on subnet %s; no route set", port.id, subnet.id)
        return port
    set_route(subnet, port.ip_address)
    return port


def remove_metadata_port(db, network_id: str) -> None:
    """Remove the network's metadata port and the route to it (with the subnet that holds it)."""
    port = find_metadata_port(db, network_id)
    if port is None:
        return
    subnet = db.get(Subnet, port.subnet_id) if port.subnet_id else None
    if subnet is not None:
        clear_route(subnet)
    ovn_cli.ovn("--if-exists", "lsp-del", port.ovn_name)
    db.delete(port)
    db.commit()
