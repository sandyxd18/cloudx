import ipaddress
import json
import logging
import os
import socket

from fastapi import HTTPException
from shared.proc import run
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import INTERNAL_VIP_ADDRESS, METADATA_LINK_LOCAL, OVN_NB_DB, PROVIDER_BRIDGE, PROVIDER_PHYSNET
from .ipam import parse_id_list, subnet_dns
from .models import Network, Port, Router, SecurityGroup, SecurityGroupRule, stable_mac

log = logging.getLogger("networking-api")

# ovn-nbctl/ovs-vsctl get --timeout=8 themselves; this is the hard stop if the process hangs anyway.
OVN_TIMEOUT = 20


def ovn(*args: str, check: bool = True) -> str:
    cmd = ["ovn-nbctl", f"--db={OVN_NB_DB}", "--timeout=8", *args]
    proc = run(cmd, check=False, timeout=OVN_TIMEOUT)
    if check and proc.returncode != 0:
        raise HTTPException(status_code=502, detail={"message": "ovn-nbctl failed", "stderr": proc.stderr.strip()})
    return proc.stdout.strip()

def _ovn_register_dns(logical_switch_name: str, hostname: str, ip_address: str) -> None:
    """
    Register a DNS record in the OVN Northbound DB for a port.

    This creates (or updates) a DNS entry in the OVN NB `DNS` table and
    associates it with the logical switch, enabling internal VM hostname
    resolution. VMs on the same network can resolve each other by hostname.

    Foundation for future Designate integration: when a Designate-like service
    is built, it can call GET /ports?has_dns=true and sync records to an external
    DNS backend (Bind9/PowerDNS) without touching this OVN internal DNS layer.
    """
    try:
        # Check if a DNS entry already exists for this switch
        existing = ovn("find", "DNS", f"external_ids:ls={logical_switch_name}", check=False)
        if existing:
            # Update existing DNS entry — add this hostname to the records
            dns_uuid = existing.split()[0]
            ovn("set", "DNS", dns_uuid,
                f'records:{hostname}="{ip_address}"',
                check=False)
        else:
            # Create a new DNS entry for this logical switch
            dns_uuid = ovn("create", "DNS",
                           f'records:"{hostname}"="{ip_address}"',
                           f"external_ids:ls={logical_switch_name}",
                           check=False)
            if dns_uuid:
                # Associate the DNS entry with the logical switch
                ovn("add", "Logical_Switch", logical_switch_name, "dns_records", dns_uuid, check=False)
    except Exception as exc:
        # DNS registration failure is non-fatal; log and continue
        print(f"[networking] WARNING: OVN DNS registration failed for {hostname}: {exc}", flush=True)

def _ovn_unregister_dns(logical_switch_name: str, hostname: str) -> None:
    """Remove a DNS hostname record from the OVN NB DNS table."""
    try:
        existing = ovn("find", "DNS", f"external_ids:ls={logical_switch_name}", check=False)
        if existing:
            dns_uuid = existing.split()[0]
            ovn("remove", "DNS", dns_uuid, "records", hostname, check=False)
    except Exception as exc:
        print(f"[networking] WARNING: OVN DNS removal failed for {hostname}: {exc}", flush=True)

def _find_ovs_vsctl() -> str | None:
    """Find ovs-vsctl binary in common installation paths."""
    import shutil
    # Try PATH first, then common OVS installation directories
    for candidate in ["ovs-vsctl", "/usr/bin/ovs-vsctl", "/usr/local/bin/ovs-vsctl",
                      "/sbin/ovs-vsctl", "/usr/sbin/ovs-vsctl"]:
        found = shutil.which(candidate)
        if found:
            return found
    return None

_OVS_VSCTL: str | None = _find_ovs_vsctl()

if _OVS_VSCTL is None:
    print("[networking-api] WARNING: ovs-vsctl not found — OVS bridge-mapping updates will be skipped.", flush=True)

def ovs(*args: str, check: bool = True) -> str:
    if _OVS_VSCTL is None:
        if check:
            raise HTTPException(status_code=503, detail={"message": "ovs-vsctl not available in this environment"})
        return ""
    cmd = [_OVS_VSCTL, "--timeout=8", *args]
    proc = run(cmd, check=False, timeout=OVN_TIMEOUT)
    if check and proc.returncode != 0:
        raise HTTPException(status_code=502, detail={"message": "ovs-vsctl failed", "stderr": proc.stderr.strip()})
    return proc.stdout.strip()

def sbctl(*args: str) -> str:
    cmd = ["ovn-sbctl", f"--db={os.environ.get('OVN_SB_DB', 'tcp:127.0.0.1:6642')}", "--timeout=8", *args]
    return run(cmd, check=False, timeout=OVN_TIMEOUT).stdout.strip()

def _chassis_table() -> list[dict]:
    """Southbound Chassis rows as {name, hostname, config}; empty when ovn-sbctl cannot answer."""
    try:
        data = json.loads(sbctl("--format=json", "--columns=name,hostname,other_config", "find", "Chassis"))["data"]
    except (ValueError, KeyError):
        return []
    return [{"name": name, "hostname": hostname, "config": dict(config[1]) if config and config[0] == "map" else {}}
            for name, hostname, config in data]

def _can_be_gateway(chassis: dict) -> bool:
    """enable-chassis-as-gw and a bridge mapping for the provider network: the chassis has an uplink to carry NAT traffic."""
    config = chassis["config"]
    mapped = [m.split(":", 1)[0] for m in config.get("ovn-bridge-mappings", "").split(",") if m]
    return "enable-chassis-as-gw" in config.get("ovn-cms-options", "").split(",") and PROVIDER_PHYSNET in mapped

def get_local_chassis_id() -> str | None:
    """Chassis to pin the router gateway to: this host's own if it can be a gateway, else the first gateway-capable one.

    The local chassis is matched by host name in the Southbound DB. Asking Open vSwitch for the system-id does not work
    here: this service runs as the unprivileged `cloudx` user, and the id changes when Open vSwitch restarts.
    Without any gateway-capable chassis (single-node labs that never set enable-chassis-as-gw) the local chassis, or
    the first one, is used as before.
    """
    chassis = _chassis_table()
    short = socket.gethostname().split(".")[0]
    mine = [c for c in chassis if c["hostname"].split(".")[0] == short]
    gateways = sorted((c for c in chassis if _can_be_gateway(c)), key=lambda c: c["hostname"])
    preference = [*(c for c in mine if _can_be_gateway(c)), *gateways, *mine, *chassis[:1]]
    return preference[0]["name"] if preference else None
def localnet_port_name(network_name: str) -> str:
    return f"{network_name}-localnet"

def localnet_commands(network_name: str, physnet: str) -> list[list[str]]:
    port_name = localnet_port_name(network_name)
    return [
        ["--may-exist", "lsp-add", network_name, port_name],
        ["lsp-set-type", port_name, "localnet"],
        ["lsp-set-addresses", port_name, "unknown"],
        ["lsp-set-options", port_name, f"network_name={physnet}"],
        ["set", "logical_switch_port", port_name, "external_ids:cloudx=true", "external_ids:provider-localnet=true"],
    ]

def ensure_ovn_bridge_mapping(physnet: str, bridge: str) -> None:
    """Add physnet:bridge mapping to OVS external_ids. Non-fatal if OVS unavailable."""
    if _OVS_VSCTL is None:
        print(f"[networking-api] WARNING: skipping bridge-mapping update ({physnet}:{bridge}) — ovs-vsctl not found", flush=True)
        return
    existing = ovs("get", "open", ".", "external_ids:ovn-bridge-mappings", check=False).strip().strip('"')
    mapping = f"{physnet}:{bridge}"
    if existing and existing != "[]":
        mappings = [item for item in existing.split(",") if item]
        if mapping in mappings:
            return
        value = ",".join([*mappings, mapping])
    else:
        value = mapping
    ovs("set", "open", ".", f"external_ids:ovn-bridge-mappings={value}", check=False)

def external_network_defaults(name: str) -> dict:
    cidr = "172.24.4.0/24"
    gateway = "172.24.4.1"
    if "/" in INTERNAL_VIP_ADDRESS:
        import ipaddress
        try:
            net = ipaddress.ip_network(INTERNAL_VIP_ADDRESS, strict=False)
            cidr = str(net)
            gateway = str(net.network_address + 1)
        except ValueError:
            pass
    # Explicit env overrides (see docs/provider-network.md). Required when the
    # provider network is bridged onto a physical LAN: network_address+1 may
    # collide with the real LAN gateway, so operators must be able to pick a
    # free IP for the OVN router's external port.
    cidr = os.getenv("PROVIDER_CIDR") or cidr
    gateway = os.getenv("PROVIDER_GATEWAY") or gateway
    return {
        "provider": True,
        "physical_network": PROVIDER_PHYSNET,
        "bridge_mapping": f"{PROVIDER_PHYSNET}:{PROVIDER_BRIDGE}",
        "provider_bridge": PROVIDER_BRIDGE,
        "provider_cidr": cidr,
        "gateway_ip": gateway,
        "allocation_start": os.getenv("PROVIDER_ALLOCATION_START") or "172.24.4.100",
        "allocation_end": os.getenv("PROVIDER_ALLOCATION_END") or "172.24.4.200",
    }

def ensure_provider_ovn(network_name: str, physnet: str, bridge: str) -> None:
    ovn("--may-exist", "ls-add", network_name)
    ovn(
        "set",
        "logical_switch",
        network_name,
        "external_ids:cloudx=true",
        "external_ids:network_type=external",
        f"external_ids:physical_network={physnet}",
        f"external_ids:bridge_mapping={physnet}:{bridge}",
    )
    for command in localnet_commands(network_name, physnet):
        ovn(*command)
    ensure_ovn_bridge_mapping(physnet, bridge)

def dhcp_options_args(cidr: str, gateway: str, dns_nameservers: list[str], server_mac: str = "02:00:00:00:00:01", mtu: int | None = None) -> list[str]:
    args = [
        "create",
        "DHCP_Options",
        f"cidr={cidr}",
        "external_ids:cloudx=true",
        f"options:server_id={gateway}",
        f"options:router={gateway}",
        f"options:server_mac={server_mac}",
        "options:lease_time=3600",
    ]
    if mtu:
        args.append(f"options:mtu={mtu}")
    if dns_nameservers:
        args.append(f"options:dns_server={{{','.join(dns_nameservers)}}}")
    return args

def dhcpv6_options_args(
    cidr: str,
    ipv6_ra_mode: str | None,
    ipv6_address_mode: str | None,
    dns_nameservers: list[str] | None = None,
) -> list[str]:
    """ovn-nbctl arguments for a DHCPv6 DHCP_Options row (ovn-nb(5): `server_id` of a DHCPv6 row is an Ethernet address).

    The values are OVSDB strings and are quoted: an unquoted `cidr=fd42:7:7::/64` is refused by ovn-nbctl ('unexpected ":"
    parsing string'). IPv4 has no colon, which is why the DHCPv4 arguments get away without.
    """
    args = [
        "create",
        "DHCP_Options",
        f'cidr="{cidr}"',
        "external_ids:cloudx=true",
        "external_ids:ipv6=true",
        f'options:server_id="{stable_mac(f"dhcpv6-{cidr}")}"',
    ]
    if "dhcpv6-stateless" in (ipv6_ra_mode, ipv6_address_mode):
        args.append('options:dhcpv6_stateless="true"')  # addresses come from RA (SLAAC), DHCPv6 only hands out options
    if dns_nameservers:
        args.append(f'options:dns_server="{{{",".join(dns_nameservers)}}}"')
    return args


def _ensure_dhcpv6_options(
    cidr: str,
    ipv6_ra_mode: str | None,
    ipv6_address_mode: str | None,
    dns_nameservers: list[str] | None = None,
) -> str | None:
    """
    Set up OVN DHCPv6 options for an IPv6 subnet.

    Mode mapping:
      dhcpv6-stateful  → DHCP_Options row; a port bound to it (lsp-set-dhcpv6-options) is offered its own address
      dhcpv6-stateless → same row with dhcpv6_stateless=true (options only, the address comes from RA)
      slaac            → Router Advertisement only — no DHCP_Options entry needed
      not given        → treated as dhcpv6-stateful

    Returns the OVN DHCP_Options UUID, or None when there is none or OVN refused it (the addresses are still
    allocated and written to the port, and cloud-init configures them from the config drive).
    """
    if ipv6_ra_mode == "slaac" and ipv6_address_mode == "slaac":
        return None
    try:
        return ovn(*dhcpv6_options_args(cidr, ipv6_ra_mode, ipv6_address_mode, dns_nameservers))
    except Exception as exc:
        import logging
        logging.getLogger("networking-api").warning("DHCPv6 options setup failed for %s: %s", cidr, exc)
        return None

# ipv6_ra_mode / ipv6_address_mode of a subnet -> address_mode of the router port's advertisements (ovn-nb(5))
RA_ADDRESS_MODES = {"slaac": "slaac", "dhcpv6-stateful": "dhcpv6_stateful", "dhcpv6-stateless": "dhcpv6_stateless"}


def first_ipv6_nameserver(nameservers: list[str]) -> str | None:
    """The one DNS server an advertisement can name: ovn-nb(5) says "OVN supports only one RDNSS server at this time",
    and an IPv4 address is no RDNSS at all."""
    for item in nameservers:
        try:
            if ipaddress.ip_address(item).version == 6:
                return item
        except ValueError:
            continue
    return None


def router_ra_args(lrp: str, ra_mode: str | None, address_mode: str | None, mtu: int, dns_nameservers: list[str] | None = None) -> list[str]:
    """ovn-nbctl arguments that make a router port send router advertisements (and answer router solicitations).

    The advertisement carries the on-link prefix and the router lifetime, i.e. what DHCPv6 cannot: without it a DHCPv6
    client gets its address as a /128 with no route. The mode is the subnet's ra_mode, else its address_mode, else
    dhcpv6-stateful (the default of the DHCPv6 row too). It also names the subnet's first IPv6 DNS server (RDNSS,
    RFC 8106), the one place a `slaac` guest without cloud-init can learn a resolver from. The values are quoted, as
    ovn-nbctl wants for DHCP_Options."""
    mode = RA_ADDRESS_MODES.get(ra_mode or address_mode or "dhcpv6-stateful", "dhcpv6_stateful")
    args = ["set", "logical_router_port", lrp,
            f'ipv6_ra_configs:address_mode="{mode}"', 'ipv6_ra_configs:send_periodic="true"', f'ipv6_ra_configs:mtu="{mtu}"']
    rdnss = first_ipv6_nameserver(dns_nameservers or [])
    if rdnss:
        args.append(f'ipv6_ra_configs:rdnss="{rdnss}"')
    return args


def ensure_router_port_ra(lrp: str, subnet, mtu: int) -> None:
    """Advertisements for a router port on an IPv6 subnet; nothing for an IPv4 one. Best effort: the guest still has the
    address and route of its static network-config, so a refusal is logged and the interface is kept."""
    if subnet.ip_version != 6:
        return
    try:
        ovn(*router_ra_args(lrp, subnet.ipv6_ra_mode, subnet.ipv6_address_mode, mtu, subnet_dns(subnet)), check=False)
    except Exception as exc:
        import logging
        logging.getLogger("networking-api").warning("router advertisements for %s not set: %s", lrp, exc)


def router_external_port_names(router_name: str) -> tuple[str, str]:
    return f"lrp-{router_name}-external", f"lsp-{router_name}-external"

def ensure_router_gateway_ovn(router: Router, network: Network, router_ip: str | None = None) -> None:
    """gateway_ip is the upstream next-hop; router_ip is the router's own address on the provider net."""
    if not network.gateway_ip or not network.provider_cidr:
        raise HTTPException(status_code=400, detail="external network is missing provider gateway/cidr")
    cidr = ipaddress.ip_network(network.provider_cidr, strict=False)
    lrp, lsp = router_external_port_names(router.ovn_name)
    port_mac = stable_mac(f"{router.id}-{network.id}-external")
    ovn("--may-exist", "lrp-add", router.ovn_name, lrp, port_mac, f"{router_ip or network.gateway_ip}/{cidr.prefixlen}")
    if router_ip and router_ip != network.gateway_ip:
        ovn("set", "logical_router_port", lrp, f'networks="{router_ip}/{cidr.prefixlen}"')
        ovn("--may-exist", "lr-route-add", router.ovn_name, "0.0.0.0/0", network.gateway_ip)
    ovn("set", "logical_router_port", lrp, "external_ids:cloudx=true", "external_ids:external-gateway=true")
    ovn("--may-exist", "lsp-add", network.ovn_name, lsp)
    ovn("set", "logical_switch_port", lsp, "external_ids:cloudx=true", "external_ids:external-gateway=true")
    ovn("lsp-set-type", lsp, "router")
    ovn("lsp-set-addresses", lsp, "router")
    ovn("lsp-set-options", lsp, f"router-port={lrp}")
    # Auto-set gateway chassis so proxy ARP and NAT flows are installed automatically
    chassis_id = get_local_chassis_id()
    if chassis_id:
        ovn("lrp-set-gateway-chassis", lrp, chassis_id, check=False)
        print(f"gateway chassis set: {lrp} -> {chassis_id}", flush=True)
    else:
        print("WARNING: could not find local chassis ID from OVN SB; run lrp-set-gateway-chassis manually", flush=True)

# OVN address set holding the metadata address; the NAT rows of every router exempt it (see exempt_metadata_from_nat).
METADATA_ADDRESS_SET = "cloudx_metadata"


def _metadata_address_set() -> str:
    """UUID of the address set with the metadata address; made when it does not exist yet."""
    found = ovn("--bare", "--columns=_uuid", "find", "address_set", f"name={METADATA_ADDRESS_SET}", check=False)
    if found:
        return found.split()[0]
    created = ovn("create", "address_set", f"name={METADATA_ADDRESS_SET}", f"addresses={METADATA_LINK_LOCAL}", check=False)
    if created:
        return created.split()[0]
    # another networking-api instance created it between our find and create (the name is unique): find it again
    found = ovn("--bare", "--columns=_uuid", "find", "address_set", f"name={METADATA_ADDRESS_SET}", check=False)
    return found.split()[0] if found else ""


def exempt_metadata_from_nat(router_name: str) -> None:
    """Leave traffic to the metadata address (169.254.169.254) out of every NAT rule of the router.

    A VM asks the metadata proxy for its data, and the proxy finds the VM by the request's source address. The router's
    `snat` rule (and a floating IP's `dnat_and_snat`) rewrote that source to the router or floating address, so the proxy
    answered 404 for every guest. `exempted_ext_ips` on the NAT row names an address set whose destinations are not
    translated. Run it after any NAT row is added; setting the same value again is harmless. It never raises: a NAT row
    that cannot be exempted only means the metadata proxy cannot tell that VM apart, which the config drive covers."""
    try:
        rows = ovn("get", "logical_router", router_name, "nat", check=False).strip("[] \n")
        uuids = [u.strip() for u in rows.split(",") if u.strip()]
        if not uuids:
            return
        address_set = _metadata_address_set()
        if not address_set:
            log.warning("metadata NAT exemption: no address set %s on %s", METADATA_ADDRESS_SET, router_name)
            return
        # one ovn-nbctl call for all rows: the commands are separated by "--"
        command: list[str] = []
        for uuid in uuids:
            command += (["--"] if command else []) + ["set", "nat", uuid, f"exempted_ext_ips={address_set}"]
        ovn(*command, check=False)
    except Exception as exc:  # the caller's own work (a FIP, a router interface) must not fail because of this
        log.warning("metadata NAT exemption for %s skipped: %s", router_name, exc)


def router_snat_logical_ips(router_name: str) -> list[str]:
    """The logical IPs (subnets) of the router's snat rows, read from its NAT records."""
    uuids = [u.strip() for u in ovn("get", "logical_router", router_name, "nat", check=False).strip("[] \n").split(",") if u.strip()]
    if not uuids:
        return []
    out = ovn("--bare", "--columns=type,logical_ip", "list", "nat", *uuids, check=False)
    found = []
    for record in out.strip().split("\n\n"):   # --bare: a column per line, a blank line between records
        lines = [line.strip() for line in record.strip().splitlines()]
        if len(lines) >= 2 and lines[0] == "snat":
            found.append(lines[1])
    return found


def nat_rule_args(router_name: str, external_ip: str, logical_ip: str) -> list[str]:
    return ["--may-exist", "lr-nat-add", router_name, "dnat_and_snat", external_ip, logical_ip]

def port_group_name(security_group_id: str) -> str:
    return f"pg_{security_group_id.replace('-', '')}"

def _matches_any_ipv6(prefix: str, v6: bool) -> bool:
    """`::/0` adds nothing to `ip6`. ovn-nbctl does not check the match, and OVN drops an ACL it cannot compile without
    saying so, so the one family not yet proven with a /0 prefix gets the plain `ip6` that the drop ACL already uses."""
    try:
        return v6 and ipaddress.ip_network(prefix, strict=False).prefixlen == 0
    except ValueError:
        return False


def acl_match(security_group_id: str, rule: SecurityGroupRule) -> str:
    port_field = "outport" if rule.direction == "ingress" else "inport"
    v6 = rule.ethertype == "IPv6"
    ip = "ip6" if v6 else "ip4"
    remote_field = f"{ip}.src" if rule.direction == "ingress" else f"{ip}.dst"
    parts = [f"{port_field} == @{port_group_name(security_group_id)}", ip]
    protocol = rule.protocol or "any"
    if protocol == "icmp":
        parts.append("icmp6" if v6 else "icmp4")
    elif protocol != "any":
        parts.append(protocol)
    if protocol in {"tcp", "udp"} and rule.port_min:
        dst_field = f"{protocol}.dst"
        if rule.port_max and rule.port_max != rule.port_min:
            parts.append(f"{rule.port_min} <= {dst_field} && {dst_field} <= {rule.port_max}")
        else:
            parts.append(f"{dst_field} == {rule.port_min}")
    if rule.remote_ip_prefix and not _matches_any_ipv6(rule.remote_ip_prefix, v6):
        parts.append(f"{remote_field} == {rule.remote_ip_prefix}")
    if rule.remote_group_id:
        # Match the remote group by the address set OVN keeps for every port group, not by `inport == @group`:
        # ovn-controller expands `@group` only to the ports bound on the chassis that evaluates the packet, so a member
        # on another compute node never matched. northd creates `<port group>_ip4` and `<port group>_ip6` itself, with
        # the addresses of all the group's ports on every chassis. Never create address sets with those names: the
        # duplicate stops northd ("multiple rows in Address_Set table to have identical values").
        parts.append(f"{remote_field} == ${port_group_name(rule.remote_group_id)}_{'ip6' if v6 else 'ip4'}")
    return " && ".join(parts)

def acl_priority(rule: SecurityGroupRule) -> str:
    if rule.protocol in {"tcp", "udp"} and rule.port_min:
        return "2002"
    return "2001"

def ensure_security_group_port_group(group: SecurityGroup) -> str:
    pg = port_group_name(group.id)
    # pg-add does not support --may-exist; check existence first
    existing = ovn("--format=list", "--columns=name", "find", "port_group", f"name={pg}", check=False)
    if not existing:
        ovn("pg-add", pg)
    ovn("set", "port_group", pg, "external_ids:cloudx=true", f"external_ids:security_group_id={group.id}", f"external_ids:name={group.name}", check=False)
    return pg

def write_acls(group: SecurityGroup, rules) -> None:
    """All rules of a group, in place of those it has. In one transaction: the old ones go when the new ones are there."""
    pg = ensure_security_group_port_group(group)
    acls = [("to-lport" if r.direction == "ingress" else "from-lport", acl_priority(r), acl_match(group.id, r), "allow-related" if r.action == "allow" else r.action) for r in rules]
    # no `!nd`: ovn-controller refuses to compile negated nominal predicates, so the flow was never installed.
    # OVN's built-in priority 65532 flows already allow ND/MLD, so a plain ip6 drop is safe.
    acls += [("to-lport", "1001", f"outport == @{pg} && {ip}", "drop") for ip in ("ip4", "ip6")]
    args = ["--type=port-group", "acl-del", pg]   # no --if-exists: acl-del does not take it; pg exists, ensured above
    for acl in acls:
        args += ["--", "--type=port-group", "--may-exist", "acl-add", pg, *acl]
    ovn(*args)


def apply_security_group_acls(db: Session, group: SecurityGroup) -> None:
    """The group is locked until the caller commits: of two changes at once, the one that writes last has read both."""
    db.scalars(select(SecurityGroup.id).where(SecurityGroup.id == group.id).with_for_update()).all()
    write_acls(group, db.scalars(select(SecurityGroupRule).where(SecurityGroupRule.security_group_id == group.id)).all())

def get_lsp_uuid(logical_port_name: str, check: bool = False) -> str | None:
    """Resolve a Logical_Switch_Port name to its OVN NB UUID.

    pg-add-port / pg-del-port require the UUID of the LSP object, not its
    name string.  With `check`, an OVN that does not answer is an error and not a
    port that is not there: a port in no port group has no ACLs.
    """
    out = ovn(
        "--format=list", "--columns=_uuid",
        "find", "Logical_Switch_Port", f"name={logical_port_name}",
        check=check,
    )
    # output looks like:  _uuid               : <uuid>
    for line in out.splitlines():
        if line.startswith("_uuid"):
            return line.split(":", 1)[-1].strip()
    return None

def refresh_port_group_membership(db: Session, port: Port) -> None:
    """Put the port into the port groups of its security groups, and take it out of the others. No other group is touched: with the number of
    groups in the cloud, each port would take longer to make. What OVN does not do or answer is an error, and the port is not made."""
    if not port.logical_port_name:
        return
    # pg-add-port / pg-del-port are not available in older OVN versions, so the generic commands are used. They want the UUID of the port, not its name.
    lsp_uuid = get_lsp_uuid(port.logical_port_name, check=True)
    if not lsp_uuid:
        log.warning("no logical port %s: it is in no security group", port.logical_port_name)
        return
    ids = parse_id_list(port.security_group_ids) if port.port_security_enabled else []
    wanted = {port_group_name(g.id): g for g in db.scalars(select(SecurityGroup).where(SecurityGroup.id.in_(ids))).all()} if ids else {}
    inside = {n for n in ovn("--bare", "--columns=name", "find", "port_group", f"ports{{>=}}{lsp_uuid}").split() if not n.startswith("pg_spoof_")}
    for pg, group in wanted.items():
        if pg not in inside and not ovn("--format=list", "--columns=name", "find", "port_group", f"name={pg}"):
            apply_security_group_acls(db, group)   # OVN does not have the group: a new database
    changes = [("add", pg) for pg in wanted.keys() - inside] + [("remove", pg) for pg in inside - wanted.keys()]
    args = [a for what, pg in sorted(changes) for a in ("--", what, "port_group", pg, "ports", lsp_uuid)][1:]
    if args:
        ovn(*args)

def apply_security_groups(db: Session, port: Port) -> None:
    refresh_port_group_membership(db, port)
