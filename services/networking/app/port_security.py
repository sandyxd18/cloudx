"""Anti-spoofing with OVN port_security (docs/anti-spoofing.md, docs/superpowers/specs/2026-12-21-ovn-anti-spoofing-design.md).

`lsp-set-addresses` only makes OVN answer ARP/ND for an address; it does not stop a guest from sending with another MAC or
IP. `lsp-set-port-security` does, with the same entries. Which of the two things happens depends on `config.anti_spoofing()`:

  enforce  the port's addresses (and allowed address pairs) are its port_security;
  audit    nothing is restricted; one port group per port holds an ACL that logs the packets `enforce` would drop
           (`cloudx-manage networking spoof-audit` reads them);
  off      nothing is done here.

A port with `port_security_enabled = false` is never restricted or audited. Ports owned by the network (`network:*`: metadata,
router, DHCP), the addresses of network load balancers and the ports of routers, VPN, BGP and metadata, which forward for other addresses, are not touched.
"""
import ipaddress
import json
import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config, ovn_cli
from .models import Port

log = logging.getLogger("networking-api")

AUDIT_PRIORITY = "3000"
GROUP_PREFIX = "pg_spoof_"
LEG_OWNER = "cloudx:loadbalancer:l4"   # the leg of a router (lb_ports.py): it forwards for other addresses
SIDE_OWNER = "cloudx:loadbalancer:side"   # one of two nodes with the same VIP (lb_ports.py)


def lsp_addresses(port: Port) -> list[str]:
    """OVN addresses of a port: "mac ip..." plus its allowed address pairs (same-MAC pairs join the main entry,
    pairs with their own MAC get one entry each), so a VIP is answered by ARP/ND. Not the VIP of a side of a load balancer: OVN would
    answer for it with both sides at once."""
    return [entries(port)[0].rsplit(" ", 1)[0]] if port.device_owner == SIDE_OWNER and port.allowed_address_pairs else entries(port)


def entries(port: Port) -> list[str]:
    """What a port may send from: its port_security."""
    pairs = json.loads(port.allowed_address_pairs or "[]")
    main = [port.mac_address, *filter(None, [port.fixed_ip, port.ipv6_address])]
    main += [p["ip_address"] for p in pairs if p.get("mac_address") in (None, port.mac_address)]
    return [" ".join(main)] + [f'{p["mac_address"]} {p["ip_address"]}' for p in pairs if p.get("mac_address") not in (None, port.mac_address)]


def managed(port: Port) -> bool:
    return bool(port.logical_port_name) and port.device_owner != LEG_OWNER and not (port.device_owner or "").startswith("network:")


def spoof_group(port_id: str) -> str:
    return f"{GROUP_PREFIX}{port_id.replace('-', '')}"


def audit_match(group: str, entries: list[str]) -> str:
    """The packets `enforce` would drop, as an OVN match for the ACL of the port's group: not sent from one of the entries.
    A MAC alone allows any address; with addresses, IPv4/ARP must come from the listed IPv4 ones and IPv6 from the listed IPv6 ones.
    The exceptions OVN makes itself are named too (0.0.0.0 for DHCP and ARP probes, fe80::/64 and :: for ND)."""
    allowed = []
    for entry in entries:
        mac, *ips = entry.split()
        parts = [f"eth.src == {mac}"]
        if ips:
            v4 = [ip for ip in ips if ipaddress.ip_network(ip, strict=False).version == 4]
            v6 = [ip for ip in ips if ipaddress.ip_network(ip, strict=False).version == 6]
            v4set, v6set = ", ".join([*v4, "0.0.0.0"]), ", ".join([*v6, "fe80::/64", "::"])
            parts += [f"(!ip4 || ip4.src == {{{v4set}}})", f"(!ip6 || ip6.src == {{{v6set}}})", f"(!arp || arp.spa == {{{v4set}}})"]
        allowed.append("(" + " && ".join(parts) + ")")
    return f"inport == @{group} && !({' || '.join(allowed)})"


def _set_audit(port: Port, entries: list[str]) -> None:
    """The group of the port with one logging ACL. Never fails a port: an audit that cannot be set is only lost."""
    group = spoof_group(port.id)
    if not ovn_cli.ovn("--format=list", "--columns=name", "find", "port_group", f"name={group}", check=False):
        ovn_cli.ovn("pg-add", group, check=False)
    uuid = ovn_cli.get_lsp_uuid(port.ovn_name)
    if uuid:
        ovn_cli.ovn("add", "port_group", group, "ports", uuid, check=False)
    ovn_cli.ovn("--type=port-group", "acl-del", group, check=False)
    ovn_cli.ovn("--type=port-group", "--log", "--severity=info", f"--name=spoof_{port.id}", "acl-add", group, "from-lport",
                AUDIT_PRIORITY, audit_match(group, entries), "allow", check=False)


def _clear_audit(port_id: str) -> None:
    _drop_group(spoof_group(port_id))


def sync_port_security(port: Port) -> None:
    """Bring OVN to what the mode says for this port (create, change of addresses or pairs, port security on or off)."""
    mode = config.anti_spoofing()
    if mode == "off" or not managed(port):
        return
    allowed = entries(port)
    protected = bool(port.port_security_enabled)
    ovn_cli.ovn("lsp-set-port-security", port.ovn_name, *(allowed if mode == "enforce" and protected else []))
    if mode == "audit":
        _set_audit(port, allowed) if protected else _clear_audit(port.id)


def _drop_group(group: str) -> None:
    """pg-del has no --if-exists (and fails when the group is missing); destroy takes it, and the group's ACLs go with it."""
    ovn_cli.ovn("--if-exists", "destroy", "Port_Group", group, check=False)


def forget(port: Port) -> None:
    """The port goes away: so does its audit group (the logical port's port_security goes with the port)."""
    if managed(port) and config.anti_spoofing() != "off":
        _clear_audit(port.id)


def _cell(value) -> list[str]:
    """An OVSDB JSON cell: a string, or ["set", [..]]."""
    if isinstance(value, list) and len(value) == 2 and value[0] == "set":
        return [str(v) for v in value[1]]
    return [] if value in (None, "") else [str(value)]


def _find(table: str, columns: str) -> list[list] | None:
    out = ovn_cli.ovn("--format=json", f"--columns={columns}", "find", table, check=False)
    try:
        return json.loads(out)["data"]
    except (ValueError, KeyError, TypeError):
        return None   # OVN could not be read this time: nothing is changed


def reconcile(db: Session) -> None:
    """One pass over every port: port_security and audit groups as the mode says; changes only what differs. Also removes the audit group of a port that is gone."""
    mode = config.anti_spoofing()
    lsps, groups = _find("Logical_Switch_Port", "name,port_security"), _find("port_group", "name")
    if lsps is None or groups is None:
        return
    current = {row[0]: set(_cell(row[1])) for row in lsps}
    present = {row[0] for row in groups if str(row[0]).startswith(GROUP_PREFIX)}
    wanted = set()
    for port in db.scalars(select(Port)).all():
        if not managed(port) or port.ovn_name not in current:
            continue
        allowed, protected = entries(port), bool(port.port_security_enabled)
        want = allowed if mode == "enforce" and protected else []
        if current[port.ovn_name] != set(want):
            ovn_cli.ovn("lsp-set-port-security", port.ovn_name, *want, check=False)
        if mode == "audit" and protected:
            wanted.add(spoof_group(port.id))
            if spoof_group(port.id) not in present:
                _set_audit(port, allowed)
    for group in present - wanted:
        _drop_group(group)
