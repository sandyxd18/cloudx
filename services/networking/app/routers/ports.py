from contextlib import contextmanager
from typing import Annotated
import json

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from shared.events import about
from shared import policy
from shared.auth_middleware import CurrentUser, InternalAuth, UserOrInternal, is_service_call, require_user_or_internal
from shared.domain import owns
from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from .. import ovn_cli
from ..config import log
from ..access import is_admin, own, require_owned, scope
from ..db import DB
from ..quota import check_quota
from ..events import _publish_net_event
from ..metadata_port import META_OWNER
from ..ipam import allocate_eui64_address, allocate_fixed_ip, format_id_list, parse_id_list, uses_eui64
from ..models import FloatingIP, Network, Port, QosPolicy, Router, SecurityGroup, Subnet, TrunkSubPort, mac, new_id
from .. import lb_ports, port_dns, port_forwards, port_security, qos_ovn, routed
from ..ovn_cli import apply_security_groups, port_group_name
from ..router_nat import announce
from ..schemas import PortIn, PortSecurityGroupsIn, PortUpdate
from ..serializers import get_by_ref, port_to_dict, require_by_ref

router = APIRouter()


def _pairs_json(pairs) -> str | None:
    return json.dumps([p.model_dump(exclude_none=True) for p in pairs]) if pairs else None


_lsp_addresses = port_security.lsp_addresses   # one definition, next to that of the port_security entries


def _allocate_ipv6(db: Session, subnet: Subnet, requested: str | None, port_mac: str) -> tuple[str, str]:
    """(mac, address). Where the guest builds its own address, an address nobody asked for is the EUI-64 one of the
    port's MAC, so the port may get a different MAC when that address is taken; a requested address is kept as given."""
    if not requested and uses_eui64(subnet):
        return allocate_eui64_address(db, subnet, port_mac, mac)
    return port_mac, allocate_fixed_ip(db, subnet, requested)


def _require_network_owner(current: dict, network: Network | None, what: str) -> None:
    """As in Neutron: on a shared or external network these reach the addresses of other projects."""
    if network is None or not owns(current, network.project_id):
        raise HTTPException(status_code=403, detail=f"only the network's project and administrators may {what}")


def _default_security_group(db: Session, current: dict) -> SecurityGroup:
    """The group a port gets when none is named: the caller's own "default" group, else the shared default of the
    installation (it belongs to no real project, so no project check applies to it)."""
    group = get_by_ref(db, SecurityGroup, "default", current=current)
    if group:
        return own(current, group, "security-group") if group.project_id not in (None, "default") else group
    group = db.scalar(select(SecurityGroup).where(SecurityGroup.name == "default", or_(SecurityGroup.project_id.is_(None), SecurityGroup.project_id == "default")))
    if not group:
        raise HTTPException(status_code=404, detail="security-group 'default' not found")
    return group


@contextmanager
def _or_nothing(db: Session, port: Port):
    """A port that cannot be finished is taken back: the caller gets an error and no id, so nobody could delete it."""
    port_id, ovn_name = port.id, port.ovn_name
    try:
        yield
    except Exception:
        db.rollback()
        stored = db.get(Port, port_id)
        limited = qos_ovn.has_qos(db, stored or port)
        if stored:
            db.delete(stored)
            db.commit()
        # best effort from here, OVN is likely what failed; the port leaves its port groups with it
        ovn_cli.ovn("--if-exists", "lsp-del", ovn_name, check=False)
        if limited:
            qos_ovn.clear_port_qos(port)
        raise


@router.post("/ports", status_code=201)
def create_port(payload: PortIn, current: Annotated[dict, Depends(policy.require("networking:port:create", require_user_or_internal))], request: Request, db: DB):
    # compute-api names the node it picked, on behalf of the user. By hand it is admin only: else a user could ask node by node
    # which segment each one reaches.
    if payload.host and not (is_admin(current) or is_service_call(request)):
        raise HTTPException(status_code=403, detail="only an administrator can name the host of a port")
    # these ports (metadata, load balancers, containers, file shares) are made by the services; a user's one would skip the port quota or the anti-spoofing
    if (payload.device_owner or "").startswith(("network:", "cloudx:")) and not (is_admin(current) or is_service_call(request)):
        raise HTTPException(status_code=403, detail="only an administrator can make a port owned by the network or a service")
    if get_by_ref(db, Port, payload.name, current=current):
        raise HTTPException(status_code=409, detail="port already exists")
    check_quota(db, current.get("project_id"), Port, "ports")
    network = require_owned(current, db, Network, payload.network, "network")
    if payload.allowed_address_pairs:
        _require_network_owner(current, network, "set allowed address pairs")
    if not payload.port_security_enabled:
        _require_network_owner(current, network, "turn port security off")
    for entry in payload.fixed_ips or []:  # a subnet named for the port must belong to the port's network
        named = db.get(Subnet, entry.get("subnet_id")) if entry.get("subnet_id") else None
        if named and named.network_id != network.id:
            raise HTTPException(status_code=404, detail="subnet not found")
    subnet = db.scalar(select(Subnet).where(Subnet.network_id == network.id).where(Subnet.ip_version == 4).order_by(Subnet.created_at))
    requested_ip = payload.fixed_ip or payload.ip_address

    # Honor fixed_ips list (dual-stack) if provided
    if payload.fixed_ips:
        for fip_entry in payload.fixed_ips:
            entry_subnet_id = fip_entry.get("subnet_id")
            entry_ip = fip_entry.get("ip_address")
            if entry_subnet_id:
                entry_subnet = db.get(Subnet, entry_subnet_id)
                if entry_subnet and entry_subnet.ip_version == 4:
                    requested_ip = requested_ip or entry_ip
                    subnet = entry_subnet

    if routed.bound_subnets(db, network.id):
        named = next((db.get(Subnet, e["subnet_id"]) for e in payload.fixed_ips if e.get("subnet_id")), None)
        subnet = routed.port_subnet(db, network, named, payload.host)

    qos_policy = require_owned(current, db, QosPolicy, payload.qos_policy_id, "qos-policy") if payload.qos_policy_id else None
    fixed_ip = allocate_fixed_ip(db, subnet, requested_ip) if subnet else requested_ip
    port_mac = mac()
    logical_switch_name = network.ovn_name
    port_id = new_id()
    logical_port_name = f"port-{port_id}"   # nothing of the user's: see Port.ovn_name
    if payload.security_group_ids:
        groups = [require_owned(current, db, SecurityGroup, group_id, "security-group") for group_id in payload.security_group_ids]
    else:
        groups = [_default_security_group(db, current)]

    # IPv6: fixed_ips can ask for it. A network with no IPv4 subnet has nothing else to give, so a port on it gets an
    # IPv6 address without naming one; on a dual-stack network IPv6 stays opt-in (fixed_ips), as before
    ipv6_address: str | None = None
    ipv6_subnet: Subnet | None = None
    if payload.fixed_ips:
        for fip_entry in payload.fixed_ips:
            entry_subnet_id = fip_entry.get("subnet_id")
            entry_ip = fip_entry.get("ip_address")
            if entry_subnet_id:
                entry_subnet = db.get(Subnet, entry_subnet_id)
                if entry_subnet and entry_subnet.ip_version == 6:
                    port_mac, ipv6_address = _allocate_ipv6(db, entry_subnet, entry_ip, port_mac)
                    ipv6_subnet = entry_subnet
    elif not requested_ip and subnet is None:
        ipv6_subnet = db.scalar(select(Subnet).where(Subnet.network_id == network.id).where(Subnet.ip_version == 6).order_by(Subnet.created_at))
        if ipv6_subnet:
            port_mac, ipv6_address = _allocate_ipv6(db, ipv6_subnet, None, port_mac)

    port = Port(
        id=port_id,
        name=payload.name,
        network_id=network.id,
        subnet_id=(subnet or ipv6_subnet).id if (subnet or ipv6_subnet) else None,
        mac_address=port_mac,
        ip_address=fixed_ip,
        fixed_ip=fixed_ip,
        ipv6_address=ipv6_address,
        dns_name=payload.dns_name,
        logical_switch_name=logical_switch_name,
        logical_port_name=logical_port_name,
        device_id=payload.device_id,
        device_owner=payload.device_owner,
        security_group_ids=format_id_list([group.id for group in groups]),
        port_security_enabled=payload.port_security_enabled,
        qos_max_kbps=payload.qos_max_kbps,
        qos_burst_kbps=payload.qos_burst_kbps,
        qos_policy_id=qos_policy.id if qos_policy else None,
        allowed_address_pairs=_pairs_json(payload.allowed_address_pairs),
        project_id=current.get("project_id"),
    )
    with _or_nothing(db, port):
        ovn_cli.ovn("--may-exist", "lsp-add", network.ovn_name, port.ovn_name)
        ovn_cli.ovn("set", "logical_switch_port", port.ovn_name, "external_ids:cloudx=true")
        if payload.device_id:
            ovn_cli.ovn("set", "logical_switch_port", port.ovn_name, f"external_ids:device_id={payload.device_id}")
        if payload.device_owner:
            ovn_cli.ovn("set", "logical_switch_port", port.ovn_name, f"external_ids:device_owner={payload.device_owner}")

        # Build OVN address string — include both IPv4 and IPv6 if dual-stack
        ovn_cli.ovn("lsp-set-addresses", port.ovn_name, *_lsp_addresses(port))
        port_security.sync_port_security(port)

        if subnet and subnet.dhcp_options_id:
            ovn_cli.ovn("lsp-set-dhcpv4-options", port.ovn_name, subnet.ovn_dhcp_options_uuid or subnet.dhcp_options_id)
        if ipv6_address and ipv6_subnet and (ipv6_subnet.ovn_dhcp_options_uuid or ipv6_subnet.dhcp_options_id):
            # best effort: the address is already in the port's addresses, DHCPv6 only lets a client ask for it
            ovn_cli.ovn("lsp-set-dhcpv6-options", port.ovn_name, ipv6_subnet.ovn_dhcp_options_uuid or ipv6_subnet.dhcp_options_id, check=False)

        db.add(port)
        if qos_ovn.has_qos(db, port):
            db.flush()  # the rows carry the port id; an OVN failure here leaves nothing stored
            qos_ovn.apply_port_qos(db, port)
        db.commit()
        db.refresh(port)
        apply_security_groups(db, port)
    port_dns.sync_ovn(db, network, port.dns_name)
    port_dns.replace([], port_dns.records(network, port))
    _publish_net_event("port.create.end", {
        "port_id":    port.id,
        "name":       port.name,
        "network_id": port.network_id,
        "fixed_ip":   port.fixed_ip,
        "device_id":  port.device_id,
        **about(port.project_id or network.project_id, current),
    })
    return port_to_dict(db, port)

@router.get("/ports")
def list_ports(current: UserOrInternal, db: DB):
    return {"items": [port_to_dict(db, p) for p in db.scalars(scope(select(Port), Port, current).order_by(Port.created_at)).all()]}

@router.get("/ports/{ref}")
def show_port(ref: str, current: UserOrInternal, db: DB):
    return port_to_dict(db, require_owned(current, db, Port, ref, "port"))

@router.post("/ports/{ref}/security-groups")
def set_port_security_groups(ref: str, payload: PortSecurityGroupsIn, current: CurrentUser, db: DB):
    port = require_owned(current, db, Port, ref, "port")
    lb_ports.require_free(port)
    groups = [require_owned(current, db, SecurityGroup, item, "security-group") for item in payload.security_group_ids]
    port.security_group_ids = format_id_list([group.id for group in groups])
    db.commit()
    db.refresh(port)
    lb_ports.follow(db, port)
    apply_security_groups(db, port)
    return port_to_dict(db, port)

@router.post("/ports/{ref}/security-groups/clear")
def clear_port_security_groups(ref: str, current: CurrentUser, db: DB):
    port = require_owned(current, db, Port, ref, "port")
    lb_ports.require_free(port)
    port.security_group_ids = None
    db.commit()
    db.refresh(port)
    lb_ports.follow(db, port)
    apply_security_groups(db, port)
    return port_to_dict(db, port)

@router.post("/ports/{ref}/security/enable")
def enable_port_security(ref: str, current: CurrentUser, db: DB):
    port = require_owned(current, db, Port, ref, "port")
    lb_ports.require_free(port)
    port.port_security_enabled = True
    if not parse_id_list(port.security_group_ids):
        # The group of the port's own project, else the installation's, whoever asks.
        default_group = db.scalar(select(SecurityGroup).where(SecurityGroup.name == "default", SecurityGroup.project_id == port.project_id)) \
            or db.scalar(select(SecurityGroup).where(SecurityGroup.name == "default", or_(SecurityGroup.project_id.is_(None), SecurityGroup.project_id == "default")))
        if default_group:
            port.security_group_ids = format_id_list([default_group.id])
    db.commit()
    db.refresh(port)
    lb_ports.follow(db, port)
    apply_security_groups(db, port)
    port_security.sync_port_security(port)
    return port_to_dict(db, port)

@router.post("/ports/{ref}/security/disable")
def disable_port_security(ref: str, current: CurrentUser, db: DB):
    port = require_owned(current, db, Port, ref, "port")
    _require_network_owner(current, db.get(Network, port.network_id), "turn port security off")
    lb_ports.require_free(port)
    port.port_security_enabled = False
    db.commit()
    db.refresh(port)
    lb_ports.follow(db, port)
    apply_security_groups(db, port)
    port_security.sync_port_security(port)
    return port_to_dict(db, port)

@router.patch("/ports/{ref}")
@router.put("/ports/{ref}")
def update_port(ref: str, payload: PortUpdate, current: Annotated[dict, Depends(policy.require("networking:port:update"))], db: DB):
    port = require_owned(current, db, Port, ref, "port")
    if payload.allowed_address_pairs is not None:
        lb_ports.require_free(port)
    if payload.allowed_address_pairs:   # an empty list, which clears them, is for the port's project too
        _require_network_owner(current, db.get(Network, port.network_id), "set allowed address pairs")
    if payload.name is not None:
        port.name = payload.name
    qos_changed = False
    if payload.qos_max_kbps is not None:
        port.qos_max_kbps, qos_changed = payload.qos_max_kbps, True
    if payload.qos_burst_kbps is not None:
        port.qos_burst_kbps, qos_changed = payload.qos_burst_kbps, True
    if "qos_policy_id" in payload.model_fields_set:  # null detaches, a missing field leaves it as it is
        policy = require_owned(current, db, QosPolicy, payload.qos_policy_id, "qos-policy") if payload.qos_policy_id else None
        port.qos_policy_id, qos_changed = (policy.id if policy else None), True
    if payload.allowed_address_pairs is not None:
        port.allowed_address_pairs = _pairs_json(payload.allowed_address_pairs)
        ovn_cli.ovn("lsp-set-addresses", port.ovn_name, *_lsp_addresses(port))
        port_security.sync_port_security(port)
    if qos_changed:
        qos_ovn.apply_port_qos(db, port)  # before the commit: when OVN refuses, the new limit is not stored either
    network = db.get(Network, port.network_id)
    old_name, old_records = port.dns_name, port_dns.records(network, port)
    if "dns_name" in payload.model_fields_set:
        port.dns_name = payload.dns_name
    db.commit()
    db.refresh(port)
    if port.dns_name != old_name:
        port_dns.sync_ovn(db, network, old_name, port.dns_name)
        port_dns.replace(old_records, port_dns.records(network, port))
    return port_to_dict(db, port)

@router.get("/ports/{ref}/ovn")
def port_ovn_show(ref: str, current: CurrentUser, db: DB):
    port = require_owned(current, db, Port, ref, "port")
    groups = []
    for group_id in parse_id_list(port.security_group_ids):
        group = db.get(SecurityGroup, group_id)
        if group:
            groups.append({"id": group.id, "name": group.name, "port_group": port_group_name(group.id)})
    return {
        "port": port_to_dict(db, port),
        "logical_port_name": port.logical_port_name,
        "port_security_enabled": port.port_security_enabled,
        "security_groups": groups,
    }

@router.delete("/ports/{ref}")
def delete_port(ref: str, current: Annotated[dict, Depends(policy.require("networking:port:delete", require_user_or_internal))], db: DB, request: Request):
    port = require_owned(current, db, Port, ref, "port")
    if port.device_owner == META_OWNER:
        raise HTTPException(status_code=409, detail="the metadata port of a network goes with its subnet")
    if port.device_id and (port.device_owner or "").startswith("compute:") and current.get("role") != "admin":
        raise HTTPException(status_code=409, detail="port is in use by a server")
    if (port.device_owner or "").startswith("cloudx:") and not (is_admin(current) or is_service_call(request)):
        raise HTTPException(status_code=409, detail=f"the port belongs to a service ({port.device_owner}) and goes with what it serves")
    return _delete_port_record(db, port)

# ── Internal port management (service-to-service, no auth) ────────────────────
# Mirrors block-store's /internal/volumes pattern: compute-worker calls these
# during instance deletion, where it has no user auth token to present.

def _disassociate_floating_ips_for_port(db: Session, port: Port) -> list[str]:
    """Reset any floating IPs bound to this port: remove the OVN NAT rule and
    clear the association so the FIP returns to DOWN/unallocated-binding state.

    Called before a port is deleted (instance teardown / purge) — otherwise the
    FIP row keeps pointing at a port that no longer exists.
    Returns the list of released floating IP addresses."""
    fips = db.scalars(
        select(FloatingIP).where(
            or_(FloatingIP.port_id == port.id,
                FloatingIP.fixed_port_id == port.id)
        )
    ).all()
    released = []
    for fip in fips:
        router = db.get(Router, fip.router_id) if fip.router_id else None
        if router and fip.floating_ip:
            ovn_cli.ovn("--if-exists", "lr-nat-del", router.ovn_name, "dnat_and_snat", fip.floating_ip, check=False)
        fip.fixed_port_id = None
        fip.port_id = None
        fip.fixed_ip_address = None
        fip.server_id = None
        fip.router_id = None
        fip.status = "DOWN"
        if router:
            announce(db, router)
        released.append(fip.floating_ip or fip.floating_ip_address or fip.id)
    if fips:
        db.commit()
    return released

def _delete_port_record(db: Session, port: Port) -> dict:
    port_forwards.forget_port(db, port)
    _disassociate_floating_ips_for_port(db, port)
    port.security_group_ids = None
    apply_security_groups(db, port)
    if qos_ovn.has_qos(db, port):
        qos_ovn.clear_port_qos(port)
    port_security.forget(port)
    lb_ports.forget(db, port)
    ovn_cli.ovn("--if-exists", "lsp-del", port.ovn_name)
    deleted = {"status": "deleted", "id": port.id, "name": port.name}
    network, dns_name = db.get(Network, port.network_id), port.dns_name
    old_records = port_dns.records(network, port)
    db.delete(port)
    db.commit()
    port_dns.sync_ovn(db, network, dns_name)
    port_dns.replace(old_records, [])
    return deleted

@router.delete("/internal/ports/{ref}", status_code=200, dependencies=[InternalAuth])
def delete_port_internal(ref: str, db: DB, device_id: str | None = None):
    """The port of a server that goes away (`device_id`). One that was there before the server stays, for the next one."""
    port = _locked(db, ref)
    if device_id and port.device_id != device_id:   # it is free already (asked twice), or another server has it by now
        return {"status": "unchanged", "id": port.id, "name": port.name}
    if port.keep:
        return _release(db, port)
    return _delete_port_record(db, port)


class PortBindingIn(BaseModel):
    """A server that takes a port which is there already."""
    device_id: str = Field(min_length=1, max_length=64)
    project_id: str | None = None   # of the server
    keep: bool = True               # false: the port goes with the server


def _locked(db: Session, ref: str) -> Port:
    port = require_by_ref(db, Port, ref, "port")
    return db.scalar(select(Port).where(Port.id == port.id).with_for_update().execution_options(populate_existing=True)) or require_by_ref(db, Port, ref, "port")


def _tell_device(db: Session, port: Port) -> None:
    """OVN and the floating IPs of the port know the server too."""
    if port.device_id:
        ovn_cli.ovn("set", "logical_switch_port", port.ovn_name, f"external_ids:device_id={port.device_id}", f"external_ids:device_owner={port.device_owner}")
    else:
        for key in ("device_id", "device_owner"):
            ovn_cli.ovn("--if-exists", "remove", "logical_switch_port", port.ovn_name, "external_ids", key, check=False)
    for fip in db.scalars(select(FloatingIP).where(or_(FloatingIP.port_id == port.id, FloatingIP.fixed_port_id == port.id))):
        fip.server_id = port.device_id


def _release(db: Session, port: Port) -> dict:
    port.device_id, port.device_owner, port.keep = None, None, False
    _tell_device(db, port)
    db.commit()
    return {"status": "released", "id": port.id, "name": port.name}


@router.put("/internal/ports/{ref}/binding", dependencies=[InternalAuth])
def bind_port(ref: str, payload: PortBindingIn, db: DB):
    """compute-api: this port is now the server's. One port is for one server, also when two ask at the same time."""
    port = _locked(db, ref)
    if port.project_id and payload.project_id and port.project_id != payload.project_id:
        raise HTTPException(status_code=409, detail=f"port {port.id} belongs to another project than the server")
    if (port.device_owner or "").startswith(("network:", "cloudx:")) or (port.device_id and port.device_id != payload.device_id):
        raise HTTPException(status_code=409, detail="port is in use")
    if db.scalar(select(TrunkSubPort.id).where(TrunkSubPort.port_id == port.id).limit(1)):
        raise HTTPException(status_code=409, detail="port is a subport of a trunk; give the server the parent port")
    port.device_id, port.device_owner, port.keep = payload.device_id, "compute:instance", payload.keep
    _tell_device(db, port)   # before the commit: when OVN refuses, nothing is stored
    db.commit()
    db.refresh(port)
    return port_to_dict(db, port)


@router.delete("/internal/ports/{ref}/binding", dependencies=[InternalAuth])
def unbind_port(ref: str, db: DB, device_id: str):
    """The server let go of the port: it is free, whoever made it."""
    port = _locked(db, ref)
    return _release(db, port) if port.device_id == device_id else {"status": "unchanged", "id": port.id, "name": port.name}

class PortMigrationIn(BaseModel):
    """The two chassis a server's port is bound to while its guest moves: the source, then the target."""
    chassis: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,252}$")]] = Field(min_length=2, max_length=2)

    @field_validator("chassis")
    @classmethod
    def _distinct(cls, value: list[str]) -> list[str]:
        if value[0] == value[1]:
            raise ValueError("the source and the target chassis must differ")
        return value


def _instance_port(db: Session, ref: str) -> Port:
    port = require_by_ref(db, Port, ref, "port")
    if port.device_owner != "compute:instance":
        raise HTTPException(status_code=409, detail=f"port {port.id} is not a server's port")
    return port


@router.put("/internal/ports/{ref}/migration", dependencies=[InternalAuth])
def start_port_migration(ref: str, payload: PortMigrationIn, db: DB):
    """Live migration (compute-worker): bind the port on both chassis; OVN lets the target's copy pass traffic only
    once the guest announces itself there (RARP), so the port never flaps between the two."""
    port = _instance_port(db, ref)
    ovn_cli.ovn("set", "Logical_Switch_Port", port.ovn_name, f'options:requested-chassis="{",".join(payload.chassis)}"',
                "options:activation-strategy=rarp")
    return {"id": port.id, "requested_chassis": payload.chassis}


@router.delete("/internal/ports/{ref}/migration", dependencies=[InternalAuth])
def end_port_migration(ref: str, db: DB):
    """After a live migration, whatever its outcome: the port binds wherever its tap has the iface-id, as before."""
    port = _instance_port(db, ref)
    for option in ("requested-chassis", "activation-strategy"):
        ovn_cli.ovn("--if-exists", "remove", "Logical_Switch_Port", port.ovn_name, "options", option)
    return {"id": port.id, "requested_chassis": None}


@router.post("/internal/ports/purge-orphaned", dependencies=[InternalAuth])
def purge_orphaned_ports(db: DB):
    """Delete compute-owned ports whose server no longer exists, and release
    floating IPs pointing at ports that are already gone.

    Historical safety net: before /internal/ports existed, compute-worker's
    port cleanup failed silently (401 against the authed endpoint), so ports
    of deleted instances accumulated; floating IPs bound to those ports kept
    referencing dead fixed IPs. A port is orphaned when its device_owner
    starts with 'compute:' and its device_id no longer matches any live
    compute_servers row (all services share the same PostgreSQL DB).
    """
    compute_ports = db.scalars(
        select(Port).where(Port.device_owner.like("compute:%"), Port.device_id.is_not(None))
    ).all()
    deleted = []
    for port in compute_ports:
        live = db.execute(
            text("SELECT 1 FROM compute_servers WHERE id = :sid AND status != 'DELETED'"),
            {"sid": port.device_id},
        ).first()
        if not live:
            try:
                gone = {"id": port.id, "name": port.name, "device_id": port.device_id}
                _release(db, port) if port.keep else _delete_port_record(db, port)
                deleted.append(gone)
            except Exception as exc:
                log.warning("could not purge orphaned port %s: %s", port.id, exc)
                continue

    # Floating IPs whose port_id no longer resolves to any port row —
    # leftovers from deletions that happened before the port-delete hook
    # existed. Release them the same way disassociate does.
    stale_fips = db.scalars(
        select(FloatingIP).where(FloatingIP.port_id.is_not(None))
    ).all()
    live_port_ids = {p.id for p in db.scalars(select(Port)).all()}
    released_fips = []
    for fip in stale_fips:
        if fip.port_id in live_port_ids:
            continue
        router = db.get(Router, fip.router_id) if fip.router_id else None
        if router and fip.floating_ip:
            ovn_cli.ovn("--if-exists", "lr-nat-del", router.ovn_name, "dnat_and_snat", fip.floating_ip, check=False)
        fip.fixed_port_id = None
        fip.port_id = None
        fip.fixed_ip_address = None
        fip.server_id = None
        fip.router_id = None
        fip.status = "DOWN"
        if router:
            announce(db, router)
        released_fips.append(fip.floating_ip or fip.floating_ip_address or fip.id)
    if released_fips:
        db.commit()

    return {"purged": len(deleted), "ports": deleted, "released_floating_ips": released_fips}
