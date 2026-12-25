"""The ports of services whose security group the service keeps: the VIP ports of load balancers, and those of file shares.

A file share network (`FILE_OWNER`): file-store-api lets in the addresses of the access rules with /internal/ports/{id}/ingress.

The VIP ports of load balancers, which load-balancer-api makes and asks for by /internal/ports/{id}/router-leg and .../ingress.

NLB: OVN balances on the switches, and no node has the VIP. A client on the VIP's own subnet still sends to the MAC of the VIP, so
the port is the leg of a small router: OVN answers for it on every node, and the router sends the packet, by then addressed to a
member, back to the switch with the member's MAC. No router of the user's is needed for that.

ALB: a node runs HAProxy behind the port. The port has a security group that load-balancer-api keeps equal to its listeners.

ALB on two nodes: each side has a port of its own (`SIDE_OWNER`, device_id = the VIP port), and the VIP is a virtual port: OVN sends
its traffic to the side that announced the address last. It leaves OVN at that side, so the sides have the security groups of the VIP.
"""
import json

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import ovn_cli, port_security
from .ipam import format_id_list, parse_id_list
from .models import Port, SecurityGroup, SecurityGroupRule, Subnet, now

OWNER = "cloudx:loadbalancer"
LEG_OWNER, SIDE_OWNER = port_security.LEG_OWNER, port_security.SIDE_OWNER
FILE_OWNER = "cloudx:fileshare"
MANAGER = {OWNER: "load-balancer", FILE_OWNER: "file-store"}   # who made the port -> who keeps its group
FOLLOWS = {"load-balancer": "the listeners of a load balancer", "file-store": "the access rules of file shares"}


def name_of(port: Port) -> str:
    """Of the router of a leg, and of the security group of an ingress."""
    return f"{'fs' if port.device_owner == FILE_OWNER else 'lb'}-{port.id}"


def require_free(port: Port) -> None:
    """A leg has no guest behind it: addresses, security groups and port security would only cut the load balancer off."""
    if port.device_owner == LEG_OWNER:
        raise HTTPException(status_code=409, detail="the port is the address of a network load balancer; its members' security groups decide who gets in")
    if port.device_owner == SIDE_OWNER:
        raise HTTPException(status_code=409, detail="the port is a side of a load balancer and follows the port of its address")


def require_unmanaged(group: SecurityGroup) -> None:
    if group.managed_by:
        raise HTTPException(status_code=409, detail=f"the security-group follows {FOLLOWS.get(group.managed_by, group.managed_by)}; add another group to the port instead")


def make_leg(db: Session, port: Port) -> None:
    subnet = db.get(Subnet, port.subnet_id)
    address, name, lsp = port.fixed_ip or port.ipv6_address, name_of(port), port.ovn_name
    port_security.forget(port)
    port.security_group_ids, port.port_security_enabled, port.device_owner = None, False, LEG_OWNER
    ovn_cli.refresh_port_group_membership(db, port)
    ovn_cli.ovn("--may-exist", "lr-add", name,
                "--", "--may-exist", "lrp-add", name, f"{name}-leg", port.mac_address, f"{address}/{subnet.cidr.split('/')[1]}",
                "--", "set", "logical_router", name, "external_ids:cloudx=true", f"external_ids:cloudx_port={port.id}",
                "--", "lsp-set-port-security", lsp, "--", "lsp-set-type", lsp, "router", "--", "lsp-set-addresses", lsp, "router",
                "--", "set", "logical_switch_port", lsp, f"options:router-port={name}-leg")
    db.commit()


def sides_of(db: Session, port: Port) -> list[Port]:
    return list(db.scalars(select(Port).where(Port.device_owner == SIDE_OWNER, Port.device_id == port.id).order_by(Port.logical_port_name)))


def make_virtual(db: Session, port: Port) -> None:
    lsp, sides = port.ovn_name, sides_of(db, port)
    if not sides:
        raise HTTPException(status_code=409, detail="the address has no sides")
    for side in sides:
        side.allowed_address_pairs = json.dumps([{"ip_address": port.fixed_ip}])
        ovn_cli.ovn("lsp-set-addresses", side.ovn_name, *port_security.lsp_addresses(side))   # as it is, unless an older version wrote it
        port_security.sync_port_security(side)
    parents = ",".join(side.ovn_name for side in sides)
    ovn_cli.ovn("lsp-set-type", lsp, "virtual", "--", "--if-exists", "remove", "Logical_Switch_Port", lsp, "options", "requested-chassis",
                "--", "set", "Logical_Switch_Port", lsp, f'options:virtual-ip="{port.fixed_ip}"', f'options:virtual-parents="{parents}"')
    follow(db, port)


def make_plain(port: Port) -> None:
    lsp = port.ovn_name
    ovn_cli.ovn("lsp-set-type", lsp, "", "--", "--if-exists", "remove", "Logical_Switch_Port", lsp, "options", "virtual-ip",
                "--", "--if-exists", "remove", "Logical_Switch_Port", lsp, "options", "virtual-parents")
    port_security.sync_port_security(port)


def follow(db: Session, port: Port) -> None:
    """The sides get the security groups of their VIP."""
    for side in sides_of(db, port) if port.device_owner == OWNER else []:
        if (side.security_group_ids or None, side.port_security_enabled) != (port.security_group_ids or None, port.port_security_enabled):
            side.security_group_ids, side.port_security_enabled = port.security_group_ids, port.port_security_enabled
            ovn_cli.refresh_port_group_membership(db, side)
            port_security.sync_port_security(side)
    db.commit()


def _group(db: Session, port: Port) -> SecurityGroup | None:
    return db.scalar(select(SecurityGroup).where(SecurityGroup.name == name_of(port), SecurityGroup.managed_by.is_not(None)))


def _chosen(db: Session, port: Port) -> list[str]:
    """The groups that somebody gave the port of a file share network made before 2.0; no "default" group."""
    ids = parse_id_list(port.security_group_ids) if port.device_owner == FILE_OWNER else []
    return [i for i in ids if (g := db.get(SecurityGroup, i)) and g.name != "default"]


def set_ingress(db: Session, port: Port, rules: list[tuple[str, int, str]]) -> None:
    """Open the port for exactly these (protocol, port, prefix), besides what other groups of the port open. Port 0: the protocol has none."""
    group, wanted = _group(db, port), sorted(set(rules))
    if not group:
        manager = MANAGER[port.device_owner]
        group = SecurityGroup(name=name_of(port), project_id=port.project_id, managed_by=manager, description=f"Follows {FOLLOWS[manager]}")
        db.add(group)
        db.flush()
        ids, have = [*_chosen(db, port), group.id], None   # in place of the group that every new port gets
    else:
        ids = parse_id_list(port.security_group_ids)
        ids += [] if group.id in ids else [group.id]
        have = db.scalars(select(SecurityGroupRule).where(SecurityGroupRule.security_group_id == group.id)).all()
    if have is None or sorted((r.protocol, int(r.port_min or 0), r.remote_ip_prefix) for r in have) != wanted:
        for rule in have or []:
            db.delete(rule)
        new = [SecurityGroupRule(security_group_id=group.id, direction="ingress", ethertype="IPv6" if ":" in prefix else "IPv4", protocol=protocol,
                                 port_min=str(number) if number else None, port_max=str(number) if number else None, remote_ip_prefix=prefix, action="allow") for protocol, number, prefix in wanted]
        db.add_all(new)
        group.updated_at = now()
        db.flush()
        _replace_acls(group, new)
    if parse_id_list(port.security_group_ids) != ids:
        port.security_group_ids = format_id_list(ids)
        ovn_cli.refresh_port_group_membership(db, port)
    follow(db, port)


def set_chassis(port: Port, chassis: str | None) -> None:
    if chassis:
        ovn_cli.ovn("set", "Logical_Switch_Port", port.ovn_name, f'options:requested-chassis="{chassis}"')
    else:
        ovn_cli.ovn("--if-exists", "remove", "Logical_Switch_Port", port.ovn_name, "options", "requested-chassis")


def _replace_acls(group: SecurityGroup, rules: list[SecurityGroupRule]) -> None:
    """In one transaction: there is no moment without rules, and a listener with many addresses takes one call."""
    pg = ovn_cli.ensure_security_group_port_group(group)
    args = ["--type=port-group", "acl-del", pg]
    acls = [(ovn_cli.acl_priority(r), ovn_cli.acl_match(group.id, r), "allow-related") for r in rules]
    for priority, match, action in [*acls, *(("1001", f"outport == @{pg} && {ip}", "drop") for ip in ("ip4", "ip6"))]:
        args += ["--", "--type=port-group", "--may-exist", "acl-add", pg, "to-lport", priority, match, action]
    ovn_cli.ovn(*args)


def forget(db: Session, port: Port) -> None:
    """The port goes: so do its router and its security group."""
    if port.device_owner == LEG_OWNER:
        ovn_cli.ovn("--if-exists", "lr-del", name_of(port))
    if group := _group(db, port):
        for rule in db.scalars(select(SecurityGroupRule).where(SecurityGroupRule.security_group_id == group.id)):
            db.delete(rule)
        ovn_cli.ovn("--if-exists", "destroy", "Port_Group", ovn_cli.port_group_name(group.id), check=False)
        db.delete(group)
