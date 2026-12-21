"""The DNS names of ports: in OVN, for the machines on the same network, and in dns-api when the network has a dns_domain."""
from shared import dns_names
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import ovn_cli
from .models import Network, Port


def _addresses(port: Port) -> list[str]:
    return [a for a in (port.fixed_ip or port.ip_address, port.ipv6_address) if a]


def sync_ovn(db: Session, network: Network, *hosts: str | None) -> None:
    """Make OVN answer each host name with the addresses of the oldest port on the network that has it, or with nothing. The
    oldest, because on a shared network a newer port may be another project's and must not take a name over."""
    for host in dict.fromkeys(h.lower() for h in hosts if h):
        ports = db.scalars(select(Port).where(Port.network_id == network.id, func.lower(Port.dns_name) == host).order_by(Port.created_at, Port.id))
        addresses = next((a for a in map(_addresses, ports) if a), None)
        if addresses:
            ovn_cli._ovn_register_dns(network.ovn_name, host, " ".join(addresses))
        else:
            ovn_cli._ovn_unregister_dns(network.ovn_name, host)


def records(network: Network, port: Port) -> list[dict]:
    """What dns-api should hold for the port: nothing without a name, a domain and a project."""
    return dns_names.port_records({"id": port.id, "project_id": port.project_id, "dns_name": port.dns_name, "dns_domain": network.dns_domain,
                                   "fixed_ip": port.fixed_ip or port.ip_address, "ipv6_address": port.ipv6_address})


def network_records(db: Session, network: Network) -> list[dict]:
    ports = db.scalars(select(Port).where(Port.network_id == network.id, Port.dns_name.is_not(None)).order_by(Port.created_at, Port.id))
    return [r for port in ports for r in records(network, port)]


def replace(old: list[dict], new: list[dict]) -> None:
    """Take the old records away, then make the new ones: a name that is refused must not leave the previous one behind.
    Needs no database session, so it can run after the response. Never raises; the dns sweep repairs what was missed."""
    if old == new:
        return
    for r in old:
        dns_names.unregister(r["owner"])
    for r in new:
        dns_names.register(r["owner"], r["project_id"], r["fqdn"], r["type"], r["records"], r["scope"])
