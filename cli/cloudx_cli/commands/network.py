import sys

import click

from cloudx_cli.app import cli
from cloudx_cli.common import DEFAULT_URLS, _api, _output


# ═══════════════════════════════════════════════════════════════════════════════
# NETWORK
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group()
@click.pass_context
def network(ctx):
    """Manage networks"""


@network.command("create")
@click.argument("name")
@click.option("--external", is_flag=True)
@click.option("--shared", is_flag=True)
@click.option("--dns-domain", help="Register new servers and ports with a DNS name under this domain, in a DNS zone of their project")
@click.pass_context
def network_create(ctx, name, external, shared, dns_domain):
    data = _api("post", f"{DEFAULT_URLS['network']}/networks", ctx.obj["profile"],
                json={"name": name, "external": external, "shared": shared, **({"dns_domain": dns_domain} if dns_domain else {})})
    _output(data, ctx.obj["fmt"])


@network.command("list")
@click.pass_context
def network_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['network']}/networks", ctx.obj["profile"])
    _output(data.get("items", []), ctx.obj["fmt"], ["id", "name", "status", "router:external", "admin_state_up", "mtu"])


@network.command("show")
@click.argument("ref")
@click.pass_context
def network_show(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['network']}/networks/{ref}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@network.command("set-qos-policy")
@click.argument("ref")
@click.argument("policy")
@click.pass_context
def network_set_qos_policy(ctx, ref, policy):
    """Apply a QoS policy (id or name) to a network: every port of it without a policy of its own takes it (not the ports of the network service)."""
    _api("patch", f"{DEFAULT_URLS['network']}/networks/{ref}", ctx.obj["profile"], json={"qos_policy_id": policy})
    click.echo(f"✓ QoS policy {policy} applied to a network {ref}")


@network.command("clear-qos-policy")
@click.argument("ref")
@click.pass_context
def network_clear_qos_policy(ctx, ref):
    """Detach the QoS policy of a network."""
    _api("patch", f"{DEFAULT_URLS['network']}/networks/{ref}", ctx.obj["profile"], json={"qos_policy_id": None})
    click.echo(f"✓ QoS policy removed from a network {ref}")


@network.command("set-dns-domain")
@click.argument("ref")
@click.argument("domain")
@click.pass_context
def network_set_dns_domain(ctx, ref, domain):
    """Register the names of a network's ports under a domain, in a DNS zone of each port's project."""
    _api("patch", f"{DEFAULT_URLS['network']}/networks/{ref}", ctx.obj["profile"], json={"dns_domain": domain})
    click.echo(f"✓ DNS domain {domain} set on network {ref}")


@network.command("clear-dns-domain")
@click.argument("ref")
@click.pass_context
def network_clear_dns_domain(ctx, ref):
    """Remove the DNS domain of a network and the records of its ports."""
    _api("patch", f"{DEFAULT_URLS['network']}/networks/{ref}", ctx.obj["profile"], json={"dns_domain": None})
    click.echo(f"✓ DNS domain removed from network {ref}")


@network.command("delete")
@click.argument("ref")
@click.pass_context
def network_delete(ctx, ref):
    _api("delete", f"{DEFAULT_URLS['network']}/networks/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Network {ref} deleted")


# ═══════════════════════════════════════════════════════════════════════════════
# SUBNET
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group()
@click.pass_context
def subnet(ctx):
    """Manage subnets"""


@subnet.command("create")
@click.argument("name")
@click.option("--network", required=True)
@click.option("--cidr", required=True)
@click.option("--gateway")
@click.option("--ip-version", type=click.Choice(["4", "6"]), default=None, help="Default: taken from --cidr")
@click.option("--dhcp/--no-dhcp", default=True)
@click.option("--dns-nameserver", "dns", multiple=True)
@click.option("--allocation-start")
@click.option("--allocation-end")
@click.option("--ipv6-ra-mode", type=click.Choice(["slaac", "dhcpv6-stateful", "dhcpv6-stateless"]),
              help="IPv6 only: how routers advertise the prefix")
@click.option("--ipv6-address-mode", type=click.Choice(["slaac", "dhcpv6-stateful", "dhcpv6-stateless"]),
              help="IPv6 only: how instances get their address")
@click.option("--segment", help="Admin: bind the subnet to this segment id of the network (routed network, IPv4 only)")
@click.pass_context
def subnet_create(ctx, name, network, cidr, gateway, ip_version, dhcp, dns, allocation_start, allocation_end,
                  ipv6_ra_mode, ipv6_address_mode, segment):
    """Create a subnet. --gateway is required for IPv4; an IPv6 subnet may go without one."""
    payload = {"name": name, "network": network, "cidr": cidr, "enable_dhcp": dhcp,
               "ip_version": int(ip_version or (6 if ":" in cidr else 4))}
    if ipv6_ra_mode:      payload["ipv6_ra_mode"] = ipv6_ra_mode
    if ipv6_address_mode: payload["ipv6_address_mode"] = ipv6_address_mode
    if gateway:           payload["gateway"] = gateway
    if dns:               payload["dns_nameservers"] = list(dns)  # the API field is a list; a joined string was a 422
    if allocation_start:  payload["allocation_start"] = allocation_start
    if allocation_end:    payload["allocation_end"] = allocation_end
    if segment:           payload["segment_id"] = segment
    data = _api("post", f"{DEFAULT_URLS['network']}/subnets", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@subnet.command("list")
@click.pass_context
def subnet_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['network']}/subnets", ctx.obj["profile"])
    _output(data.get("items", []), ctx.obj["fmt"], ["id", "name", "cidr", "gateway_ip", "network_id", "ip_version"])


@subnet.command("show")
@click.argument("ref")
@click.pass_context
def subnet_show(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['network']}/subnets/{ref}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@subnet.command("delete")
@click.argument("ref")
@click.pass_context
def subnet_delete(ctx, ref):
    _api("delete", f"{DEFAULT_URLS['network']}/subnets/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Subnet {ref} deleted")


# ═══════════════════════════════════════════════════════════════════════════════
# ROUTER
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group()
@click.pass_context
def router(ctx):
    """Manage routers"""


@router.command("create")
@click.argument("name")
@click.pass_context
def router_create(ctx, name):
    data = _api("post", f"{DEFAULT_URLS['network']}/routers", ctx.obj["profile"],
                json={"name": name})
    _output(data, ctx.obj["fmt"])


@router.command("list")
@click.pass_context
def router_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['network']}/routers", ctx.obj["profile"])
    _output(data.get("items", []), ctx.obj["fmt"], ["id", "name", "status", "admin_state_up"])


@router.command("show")
@click.argument("ref")
@click.pass_context
def router_show(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['network']}/routers/{ref}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@router.command("delete")
@click.argument("ref")
@click.pass_context
def router_delete(ctx, ref):
    _api("delete", f"{DEFAULT_URLS['network']}/routers/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Router {ref} deleted")


@router.command("set-gateway")
@click.argument("ref")
@click.argument("network")
@click.pass_context
def router_set_gateway(ctx, ref, network):
    _api("post", f"{DEFAULT_URLS['network']}/routers/{ref}/gateway",
         ctx.obj["profile"], json={"external_network": network})
    click.echo(f"✓ Gateway set on router {ref}")


@router.command("clear-gateway")
@click.argument("ref")
@click.pass_context
def router_clear_gateway(ctx, ref):
    """Remove the external gateway of a router (refused while floating IPs go through it)."""
    _api("delete", f"{DEFAULT_URLS['network']}/routers/{ref}/gateway", ctx.obj["profile"])
    click.echo(f"✓ Gateway cleared on router {ref}")


@router.command("set-qos-policy")
@click.argument("ref")
@click.argument("policy")
@click.pass_context
def router_set_qos_policy(ctx, ref, policy):
    """Apply a QoS policy (id or name) to a router: it limits the traffic of the gateway address, the one the instances without a floating IP leave from."""
    _api("patch", f"{DEFAULT_URLS['network']}/routers/{ref}", ctx.obj["profile"], json={"qos_policy_id": policy})
    click.echo(f"✓ QoS policy {policy} applied to a router {ref}")


@router.command("clear-qos-policy")
@click.argument("ref")
@click.pass_context
def router_clear_qos_policy(ctx, ref):
    """Detach the QoS policy of a router."""
    _api("patch", f"{DEFAULT_URLS['network']}/routers/{ref}", ctx.obj["profile"], json={"qos_policy_id": None})
    click.echo(f"✓ QoS policy removed from a router {ref}")


@router.command("add-interface")
@click.argument("ref")
@click.option("--subnet", required=True)
@click.pass_context
def router_add_interface(ctx, ref, subnet):
    _api("post", f"{DEFAULT_URLS['network']}/routers/{ref}/interfaces",
         ctx.obj["profile"], json={"subnet": subnet})
    click.echo(f"✓ Interface added to router {ref}")


@router.command("remove-interface")
@click.argument("ref")
@click.argument("subnet")
@click.pass_context
def router_remove_interface(ctx, ref, subnet):
    _api("delete", f"{DEFAULT_URLS['network']}/routers/{ref}/interfaces/{subnet}",
         ctx.obj["profile"])
    click.echo(f"✓ Interface removed from router {ref}")


# ═══════════════════════════════════════════════════════════════════════════════
# PORT
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group()
@click.pass_context
def port(ctx):
    """Manage network ports"""


@port.command("list")
@click.pass_context
def port_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['network']}/ports", ctx.obj["profile"])
    _output(data.get("items", []), ctx.obj["fmt"], ["id", "name", "fixed_ip", "mac_address", "status"])


@port.command("show")
@click.argument("ref")
@click.pass_context
def port_show(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['network']}/ports/{ref}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


SERVER_PAGE = 1000   # the most compute-api returns per page
SERVICE_OWNERS = ("network:", "cloudx:")   # metadata ports; load balancer VIPs, file shares, containers


def _servers_using(port_id: str, profile: str) -> list[str]:
    """Names of the servers whose records list the port as their first or an added port, read page by page."""
    users, marker = [], None
    while True:
        params = {"limit": SERVER_PAGE, **({"marker": marker} if marker else {})}
        page = _api("get", f"{DEFAULT_URLS['compute']}/servers", profile, params=params)
        items = page.get("items", page) if isinstance(page, dict) else page
        users += [s.get("name") or s["id"] for s in items
                  if port_id == s.get("port_id") or port_id in (s.get("extra_port_ids") or "").split(",")]
        if len(items) < params["limit"]:
            return users
        marker = items[-1]["id"]


@port.command("delete")
@click.argument("ref")
@click.option("--force", is_flag=True, help="Delete a port that a server, a router or another service still uses")
@click.pass_context
def port_delete(ctx, ref, force):
    """Delete a port. A port that something uses is refused: detach a server's port first with `cloudx server port remove`."""
    data = _api("get", f"{DEFAULT_URLS['network']}/ports/{ref}", ctx.obj["profile"])
    if not force:
        # Who uses a port is read from the servers' records and from the owners CloudX services give their ports.
        # device_id and other device_owner values are free text a user sets on POST /ports, and
        # `server port add --network` makes a port with no device_id at all.
        users = _servers_using(data["id"], ctx.obj["profile"])
        owner = data.get("device_owner") or ""
        if users:
            raise click.ClickException(
                f"port {ref} is used by {', '.join(users)}; detach it first with `cloudx server port remove`, or pass --force")
        if owner.startswith(SERVICE_OWNERS):
            raise click.ClickException(f"port {ref} is used by {owner} {data.get('device_id') or ''}".rstrip()
                                       + "; pass --force to delete it anyway")
    _api("delete", f"{DEFAULT_URLS['network']}/ports/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Port {ref} deleted")


@port.command("set-security-group")
@click.argument("ref")
@click.option("--security-group", "sgs", multiple=True, required=True)
@click.pass_context
def port_set_sg(ctx, ref, sgs):
    _api("post", f"{DEFAULT_URLS['network']}/ports/{ref}/security-groups",
         ctx.obj["profile"], json={"security_groups": list(sgs)})
    click.echo(f"✓ Security groups updated on port {ref}")


@port.command("clear-security-groups")
@click.argument("ref")
@click.pass_context
def port_clear_sg(ctx, ref):
    _api("post", f"{DEFAULT_URLS['network']}/ports/{ref}/security-groups/clear",
         ctx.obj["profile"])
    click.echo(f"✓ Security groups cleared on port {ref}")


@port.command("set-dns-name")
@click.argument("ref")
@click.argument("name")
@click.pass_context
def port_set_dns_name(ctx, ref, name):
    """Give a port a host name (one DNS label) on its network and, when the network has a DNS domain, in DNS."""
    _api("patch", f"{DEFAULT_URLS['network']}/ports/{ref}", ctx.obj["profile"], json={"dns_name": name})
    click.echo(f"✓ DNS name {name} set on port {ref}")


@port.command("clear-dns-name")
@click.argument("ref")
@click.pass_context
def port_clear_dns_name(ctx, ref):
    """Remove the host name of a port and its DNS records."""
    _api("patch", f"{DEFAULT_URLS['network']}/ports/{ref}", ctx.obj["profile"], json={"dns_name": None})
    click.echo(f"✓ DNS name removed from port {ref}")


@port.command("set-qos-policy")
@click.argument("ref")
@click.argument("policy")
@click.pass_context
def port_set_qos_policy(ctx, ref, policy):
    """Apply a QoS policy (id or name) to a port: its rules reach OVN at once."""
    _api("patch", f"{DEFAULT_URLS['network']}/ports/{ref}", ctx.obj["profile"], json={"qos_policy_id": policy})
    click.echo(f"✓ QoS policy {policy} applied to port {ref}")


@port.command("clear-qos-policy")
@click.argument("ref")
@click.pass_context
def port_clear_qos_policy(ctx, ref):
    """Detach the QoS policy of a port."""
    _api("patch", f"{DEFAULT_URLS['network']}/ports/{ref}", ctx.obj["profile"], json={"qos_policy_id": None})
    click.echo(f"✓ QoS policy removed from port {ref}")


# ═══════════════════════════════════════════════════════════════════════════════
# QOS POLICY
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("qos-policy")
@click.pass_context
def qos_policy(ctx):
    """Manage QoS policies: bandwidth limits and DSCP marking, applied to ports"""


@qos_policy.command("create")
@click.argument("name")
@click.option("--description")
@click.option("--shared", is_flag=True, help="Let every project use the policy")
@click.pass_context
def qos_policy_create(ctx, name, description, shared):
    payload: dict = {"name": name, "shared": shared}
    if description:
        payload["description"] = description
    _output(_api("post", f"{DEFAULT_URLS['network']}/qos/policies", ctx.obj["profile"], json=payload), ctx.obj["fmt"])


@qos_policy.command("list")
@click.pass_context
def qos_policy_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['network']}/qos/policies", ctx.obj["profile"])
    _output(data.get("policies", []), ctx.obj["fmt"], ["id", "name", "shared", "description"])


@qos_policy.command("show")
@click.argument("ref")
@click.pass_context
def qos_policy_show(ctx, ref):
    _output(_api("get", f"{DEFAULT_URLS['network']}/qos/policies/{ref}", ctx.obj["profile"]), ctx.obj["fmt"])


@qos_policy.command("delete")
@click.argument("ref")
@click.pass_context
def qos_policy_delete(ctx, ref):
    """Delete a policy. A policy that a port still uses is refused: clear it from the port first."""
    _api("delete", f"{DEFAULT_URLS['network']}/qos/policies/{ref}", ctx.obj["profile"])
    click.echo(f"✓ QoS policy {ref} deleted")


@qos_policy.command("bandwidth-rule-add")
@click.argument("policy")
@click.option("--max-kbps", type=int, required=True, help="Limit in kilobits per second")
@click.option("--burst-kbps", type=int, default=0, show_default=True)
@click.option("--direction", type=click.Choice(["egress", "ingress"]), default="egress", show_default=True,
              help="egress is what the VM sends, ingress what it receives")
@click.pass_context
def qos_bandwidth_rule_add(ctx, policy, max_kbps, burst_kbps, direction):
    data = _api("post", f"{DEFAULT_URLS['network']}/qos/policies/{policy}/bandwidth_limit_rules", ctx.obj["profile"],
                json={"max_kbps": max_kbps, "max_burst_kbps": burst_kbps, "direction": direction})
    _output(data, ctx.obj["fmt"])


@qos_policy.command("bandwidth-rule-delete")
@click.argument("policy")
@click.argument("rule")
@click.pass_context
def qos_bandwidth_rule_delete(ctx, policy, rule):
    _api("delete", f"{DEFAULT_URLS['network']}/qos/policies/{policy}/bandwidth_limit_rules/{rule}", ctx.obj["profile"])
    click.echo(f"✓ Rule {rule} deleted")


@qos_policy.command("dscp-rule-add")
@click.argument("policy")
@click.option("--dscp-mark", type=int, required=True, help="DSCP value, e.g. 46 (EF) or 26 (AF31)")
@click.pass_context
def qos_dscp_rule_add(ctx, policy, dscp_mark):
    data = _api("post", f"{DEFAULT_URLS['network']}/qos/policies/{policy}/dscp_marking_rules", ctx.obj["profile"],
                json={"dscp_mark": dscp_mark})
    _output(data, ctx.obj["fmt"])


@qos_policy.command("dscp-rule-delete")
@click.argument("policy")
@click.argument("rule")
@click.pass_context
def qos_dscp_rule_delete(ctx, policy, rule):
    _api("delete", f"{DEFAULT_URLS['network']}/qos/policies/{policy}/dscp_marking_rules/{rule}", ctx.obj["profile"])
    click.echo(f"✓ Rule {rule} deleted")


# ═══════════════════════════════════════════════════════════════════════════════
# ADDRESS SCOPE and SUBNET POOL
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("address-scope")
@click.pass_context
def address_scope(ctx):
    """Manage address scopes: subnet pools in one scope never overlap"""


@address_scope.command("create")
@click.argument("name")
@click.option("--ip-version", type=click.Choice(["4", "6"]), default="4", show_default=True)
@click.option("--shared", is_flag=True)
@click.pass_context
def address_scope_create(ctx, name, ip_version, shared):
    data = _api("post", f"{DEFAULT_URLS['network']}/address-scopes", ctx.obj["profile"],
                json={"name": name, "ip_version": int(ip_version), "shared": shared})
    _output(data, ctx.obj["fmt"])


@address_scope.command("list")
@click.pass_context
def address_scope_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['network']}/address-scopes", ctx.obj["profile"])
    _output(data.get("address_scopes", []), ctx.obj["fmt"], ["id", "name", "ip_version", "shared", "project_id"])


@address_scope.command("show")
@click.argument("ref")
@click.pass_context
def address_scope_show(ctx, ref):
    _output(_api("get", f"{DEFAULT_URLS['network']}/address-scopes/{ref}", ctx.obj["profile"]), ctx.obj["fmt"])


@address_scope.command("delete")
@click.argument("ref")
@click.pass_context
def address_scope_delete(ctx, ref):
    _api("delete", f"{DEFAULT_URLS['network']}/address-scopes/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Address scope {ref} deleted")


@cli.group("subnet-pool")
@click.pass_context
def subnet_pool(ctx):
    """Manage subnet pools: a subnet made from a pool gets its CIDR from the pool"""


@subnet_pool.command("create")
@click.argument("name")
@click.option("--prefix", "prefixes", multiple=True, required=True, help="A CIDR of the pool; repeat for more")
@click.option("--default-prefixlen", type=int, default=24, show_default=True)
@click.option("--address-scope", "scope_ref", help="Address scope (id or name) the pool belongs to")
@click.option("--shared", is_flag=True)
@click.pass_context
def subnet_pool_create(ctx, name, prefixes, default_prefixlen, scope_ref, shared):
    payload: dict = {"name": name, "prefixes": list(prefixes), "default_prefixlen": default_prefixlen, "shared": shared}
    if scope_ref:
        payload["address_scope_id"] = scope_ref
    _output(_api("post", f"{DEFAULT_URLS['network']}/subnetpools", ctx.obj["profile"], json=payload), ctx.obj["fmt"])


@subnet_pool.command("list")
@click.pass_context
def subnet_pool_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['network']}/subnetpools", ctx.obj["profile"])
    _output(data.get("subnet_pools", []), ctx.obj["fmt"], ["id", "name", "prefixes", "default_prefixlen", "address_scope_id", "shared"])


@subnet_pool.command("show")
@click.argument("pool_id")
@click.pass_context
def subnet_pool_show(ctx, pool_id):
    _output(_api("get", f"{DEFAULT_URLS['network']}/subnetpools/{pool_id}", ctx.obj["profile"]), ctx.obj["fmt"])


@subnet_pool.command("delete")
@click.argument("pool_id", metavar="POOL_ID")
@click.pass_context
def subnet_pool_delete(ctx, pool_id):
    """Delete a pool by its id (the API takes the id only)."""
    _api("delete", f"{DEFAULT_URLS['network']}/subnetpools/{pool_id}", ctx.obj["profile"])
    click.echo(f"✓ Subnet pool {pool_id} deleted")


@subnet_pool.command("set-address-scope")
@click.argument("pool_id")
@click.argument("scope_ref")
@click.pass_context
def subnet_pool_set_scope(ctx, pool_id, scope_ref):
    _api("patch", f"{DEFAULT_URLS['network']}/subnetpools/{pool_id}", ctx.obj["profile"], json={"address_scope_id": scope_ref})
    click.echo(f"✓ Pool {pool_id} is in address scope {scope_ref}")


@subnet_pool.command("unset-address-scope")
@click.argument("pool_id")
@click.pass_context
def subnet_pool_unset_scope(ctx, pool_id):
    _api("patch", f"{DEFAULT_URLS['network']}/subnetpools/{pool_id}", ctx.obj["profile"], json={"address_scope_id": None})
    click.echo(f"✓ Pool {pool_id} left its address scope")


# ═══════════════════════════════════════════════════════════════════════════════
# NETWORK SEGMENT and RBAC
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("network-segment")
@click.pass_context
def network_segment(ctx):
    """Manage network segments (admin): flat and VLAN segments get an OVN localnet port"""


@network_segment.command("create")
@click.option("--network", required=True, help="Network (id or name)")
@click.option("--type", "network_type", type=click.Choice(["flat", "vlan", "geneve"]), required=True)
@click.option("--physical-network", help="Physical network name, for flat and vlan")
@click.option("--segmentation-id", type=int, help="VLAN id, for vlan")
@click.option("--name")
@click.pass_context
def network_segment_create(ctx, network, network_type, physical_network, segmentation_id, name):
    payload: dict = {"network": network, "network_type": network_type}
    if physical_network:
        payload["physical_network"] = physical_network
    if segmentation_id is not None:
        payload["segmentation_id"] = segmentation_id
    if name:
        payload["name"] = name
    _output(_api("post", f"{DEFAULT_URLS['network']}/segments", ctx.obj["profile"], json=payload), ctx.obj["fmt"])


@network_segment.command("list")
@click.option("--network", help="Only the segments of this network")
@click.pass_context
def network_segment_list(ctx, network):
    url = f"{DEFAULT_URLS['network']}/segments" + (f"?network={network}" if network else "")
    data = _api("get", url, ctx.obj["profile"])
    _output(data.get("segments", []), ctx.obj["fmt"], ["id", "name", "network_id", "network_type", "physical_network", "segmentation_id"])


@network_segment.command("delete")
@click.argument("segment_id", metavar="SEGMENT")
@click.pass_context
def network_segment_delete(ctx, segment_id):
    """Delete a segment, by id or by name."""
    _api("delete", f"{DEFAULT_URLS['network']}/segments/{segment_id}", ctx.obj["profile"])
    click.echo(f"✓ Segment {segment_id} deleted")


@cli.group("rbac")
@click.pass_context
def rbac(ctx):
    """Share a network, a QoS policy, a subnet pool, an address scope or a security group with other projects (access_as_shared), or narrow who may use an external network (access_as_external)"""


@rbac.command("create")
@click.option("--network", help="Network (id or name)")
@click.option("--qos-policy", help="QoS policy (id or name)")
@click.option("--subnet-pool", help="Subnet pool (id or name)")
@click.option("--address-scope", help="Address scope (id or name)")
@click.option("--security-group", help="Security group (id or name); the target project uses it by id")
@click.option("--action", type=click.Choice(["access_as_shared", "access_as_external"]), default="access_as_shared", show_default=True,
              help="access_as_external is for an external network only")
@click.option("--target-project", required=True, help="A project id, or * for every project")
@click.pass_context
def rbac_create(ctx, network, qos_policy, subnet_pool, address_scope, security_group, action, target_project):
    """Name exactly one object: --network, --qos-policy, --subnet-pool, --address-scope or --security-group."""
    named = [(kind, ref) for kind, ref in (("network", network), ("qos_policy", qos_policy), ("subnetpool", subnet_pool),
                                           ("address_scope", address_scope), ("security_group", security_group)) if ref]
    if len(named) != 1:
        raise click.UsageError("name exactly one of --network, --qos-policy, --subnet-pool, --address-scope, --security-group")
    kind, ref = named[0]
    if action == "access_as_external" and kind != "network":
        raise click.UsageError("access_as_external is for a network")
    data = _api("post", f"{DEFAULT_URLS['network']}/rbac-policies", ctx.obj["profile"],
                json={"object_type": kind, "object_id": ref, "action": action, "target_project": target_project})
    _output(data, ctx.obj["fmt"])


@rbac.command("list")
@click.pass_context
def rbac_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['network']}/rbac-policies", ctx.obj["profile"])
    _output(data.get("rbac_policies", []), ctx.obj["fmt"], ["id", "object_type", "object_id", "action", "target_project", "project_id"])


@rbac.command("delete")
@click.argument("entry_id")
@click.pass_context
def rbac_delete(ctx, entry_id):
    _api("delete", f"{DEFAULT_URLS['network']}/rbac-policies/{entry_id}", ctx.obj["profile"])
    click.echo(f"✓ RBAC policy {entry_id} deleted")


# ═══════════════════════════════════════════════════════════════════════════════
# FLOATING IP
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("floating-ip")
@click.pass_context
def floating_ip(ctx):
    """Manage floating IPs"""


@floating_ip.command("create")
@click.argument("network")
@click.pass_context
def fip_create(ctx, network):
    data = _api("post", f"{DEFAULT_URLS['network']}/floating-ips", ctx.obj["profile"],
                json={"network": network})
    _output(data, ctx.obj["fmt"])


@floating_ip.command("list")
@click.pass_context
def fip_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['network']}/floating-ips", ctx.obj["profile"])
    _output(data.get("items", []), ctx.obj["fmt"], ["id", "floating_ip_address", "fixed_ip_address", "status", "router_id", "ptr"])


@floating_ip.command("associate")
@click.argument("ip")
@click.option("--server", required=True)
@click.option("--router", required=True)
@click.pass_context
def fip_associate(ctx, ip, server, router):
    port = _api("get", f"{DEFAULT_URLS['compute']}/servers/{server}",
                ctx.obj["profile"]).get("port_id")
    if not port:
        click.echo(f"❌ No port found for server '{server}'", err=True)
        sys.exit(1)
    _api("post", f"{DEFAULT_URLS['network']}/floating-ips/{ip}/associate",
         ctx.obj["profile"], json={"server": server, "port": port, "router": router})
    click.echo(f"✓ Floating IP {ip} associated")


@floating_ip.command("disassociate")
@click.argument("ip")
@click.pass_context
def fip_disassociate(ctx, ip):
    _api("post", f"{DEFAULT_URLS['network']}/floating-ips/{ip}/disassociate",
         ctx.obj["profile"])
    click.echo(f"✓ Floating IP {ip} disassociated")


@floating_ip.command("show")
@click.argument("ip")
@click.pass_context
def fip_show(ctx, ip):
    data = _api("get", f"{DEFAULT_URLS['network']}/floating-ips/{ip}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@floating_ip.command("set")
@click.argument("ref")
@click.option("--ptr", default=None, help="Host name that the address leads back to (reverse DNS)")
@click.option("--no-ptr", is_flag=True, help="The automatic name again")
@click.pass_context
def fip_set(ctx, ref, ptr, no_ptr):
    """Change a floating IP."""
    if bool(ptr) == no_ptr:
        raise click.UsageError("give either --ptr NAME or --no-ptr")
    data = _api("patch", f"{DEFAULT_URLS['network']}/floating-ips/{ref}", ctx.obj["profile"], json={"ptr": ptr or None})
    click.echo(f"✓ {data['floating_ip_address']} leads back to {data['ptr'] or 'its automatic name'}")


@floating_ip.command("set-qos-policy")
@click.argument("ref")
@click.argument("policy")
@click.pass_context
def fip_set_qos_policy(ctx, ref, policy):
    """Apply a QoS policy (id or name) to a floating IP: it limits the traffic of the address while it is associated."""
    _api("patch", f"{DEFAULT_URLS['network']}/floating-ips/{ref}", ctx.obj["profile"], json={"qos_policy_id": policy})
    click.echo(f"✓ QoS policy {policy} applied to a floating IP {ref}")


@floating_ip.command("clear-qos-policy")
@click.argument("ref")
@click.pass_context
def fip_clear_qos_policy(ctx, ref):
    """Detach the QoS policy of a floating IP."""
    _api("patch", f"{DEFAULT_URLS['network']}/floating-ips/{ref}", ctx.obj["profile"], json={"qos_policy_id": None})
    click.echo(f"✓ QoS policy removed from a floating IP {ref}")


@floating_ip.group("port-forwarding")
@click.pass_context
def port_forwarding(ctx):
    """Ports of one floating IP that lead to ports of different servers"""


@port_forwarding.command("create")
@click.argument("ip")
@click.option("--external-port", type=click.IntRange(1, 65535), required=True, help="Port of the floating IP")
@click.option("--internal-port", type=click.IntRange(1, 65535), required=True, help="Port of the server")
@click.option("--protocol", type=click.Choice(["tcp", "udp"]), default="tcp", show_default=True)
@click.option("--server", help="Name or id of the server")
@click.option("--port", help="Port (network interface) of the server, when it has several")
@click.option("--address", help="Address of the server")
@click.option("--description")
@click.pass_context
def port_forwarding_create(ctx, ip, external_port, internal_port, protocol, server, port, address, description):
    """Lead a port of a floating IP, one without a server, to a port of a server. The security groups of the server still decide who may
    come in."""
    if sum(map(bool, (server, port, address))) != 1:
        raise click.UsageError("give one of --server, --port and --address")
    if server:
        port = _api("get", f"{DEFAULT_URLS['compute']}/servers/{server}", ctx.obj["profile"]).get("port_id")
        if not port:
            click.echo(f"❌ No port found for server '{server}'", err=True)
            sys.exit(1)
    body = {"protocol": protocol, "external_port": external_port, "internal_port": internal_port, "internal_port_id": port,
            "internal_ip_address": address, "description": description}
    data = _api("post", f"{DEFAULT_URLS['network']}/floatingips/{ip}/port_forwardings", ctx.obj["profile"],
                json={k: v for k, v in body.items() if v is not None})
    _output(data, ctx.obj["fmt"])


@port_forwarding.command("list")
@click.argument("ip")
@click.pass_context
def port_forwarding_list(ctx, ip):
    data = _api("get", f"{DEFAULT_URLS['network']}/floatingips/{ip}/port_forwardings", ctx.obj["profile"])
    _output(data.get("port_forwardings", []), ctx.obj["fmt"], ["id", "protocol", "external_port", "internal_ip_address", "internal_port", "description"])


@port_forwarding.command("delete")
@click.argument("ip")
@click.argument("rule_id")
@click.pass_context
def port_forwarding_delete(ctx, ip, rule_id):
    _api("delete", f"{DEFAULT_URLS['network']}/floatingips/{ip}/port_forwardings/{rule_id}", ctx.obj["profile"])
    click.echo(f"✓ Port forwarding {rule_id} deleted")


@floating_ip.command("delete")
@click.argument("ip")
@click.pass_context
def fip_delete(ctx, ip):
    _api("delete", f"{DEFAULT_URLS['network']}/floating-ips/{ip}", ctx.obj["profile"])
    click.echo(f"✓ Floating IP {ip} deleted")


# ═══════════════════════════════════════════════════════════════════════════════
# SECURITY GROUP
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("security-group")
@click.pass_context
def security_group(ctx):
    """Manage security groups"""


@security_group.command("create")
@click.argument("name")
@click.option("--description", "-d", default="")
@click.pass_context
def sg_create(ctx, name, description):
    data = _api("post", f"{DEFAULT_URLS['network']}/security-groups", ctx.obj["profile"],
                json={"name": name, "description": description})
    _output(data, ctx.obj["fmt"])


@security_group.command("list")
@click.pass_context
def sg_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['network']}/security-groups", ctx.obj["profile"])
    _output(data.get("items", []), ctx.obj["fmt"], ["id", "name", "description"])


@security_group.command("show")
@click.argument("ref")
@click.pass_context
def sg_show(ctx, ref):
    data = _api("get", f"{DEFAULT_URLS['network']}/security-groups/{ref}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@security_group.command("delete")
@click.argument("ref")
@click.pass_context
def sg_delete(ctx, ref):
    _api("delete", f"{DEFAULT_URLS['network']}/security-groups/{ref}", ctx.obj["profile"])
    click.echo(f"✓ Security group {ref} deleted")


@security_group.group("rule")
def sg_rule():
    """Manage security group rules"""


@sg_rule.command("add")
@click.argument("sg_ref")
@click.option("--direction", type=click.Choice(["ingress", "egress"]), default="ingress")
@click.option("--protocol", type=click.Choice(["tcp", "udp", "icmp", "any"]), default="tcp")
@click.option("--port", type=int)
@click.option("--port-range-min", type=int)
@click.option("--port-range-max", type=int)
@click.option("--ethertype", type=click.Choice(["IPv4", "IPv6"]), default=None, help="Default: IPv6 if --remote-ip is an IPv6 prefix, else IPv4")
@click.option("--remote-ip", default=None, help="Remote prefix. Default: 0.0.0.0/0, or ::/0 with --ethertype IPv6")
@click.pass_context
def sg_rule_add(ctx, sg_ref, direction, protocol, port, port_range_min, port_range_max, ethertype, remote_ip):
    """Add a rule. The default security group only carries IPv4 rules: IPv6 traffic needs rules with --ethertype IPv6."""
    ethertype = ethertype or ("IPv6" if remote_ip and ":" in remote_ip else "IPv4")
    remote_ip = remote_ip or ("::/0" if ethertype == "IPv6" else "0.0.0.0/0")
    payload = {"direction": direction, "protocol": protocol, "ethertype": ethertype, "remote_ip_prefix": remote_ip}
    if port:             payload["port_min"] = payload["port_max"] = port
    if port_range_min:   payload["port_min"] = port_range_min
    if port_range_max:   payload["port_max"] = port_range_max
    data = _api("post", f"{DEFAULT_URLS['network']}/security-groups/{sg_ref}/rules",
                ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@sg_rule.command("list")
@click.argument("sg_ref")
@click.pass_context
def sg_rule_list(ctx, sg_ref):
    data = _api("get", f"{DEFAULT_URLS['network']}/security-groups/{sg_ref}/rules", ctx.obj["profile"])
    _output(data.get("items", data), ctx.obj["fmt"],
            ["id", "direction", "protocol", "port_min", "port_max", "remote_ip_prefix"])


@sg_rule.command("delete")
@click.argument("rule_id")
@click.pass_context
def sg_rule_delete(ctx, rule_id):
    _api("delete", f"{DEFAULT_URLS['network']}/security-group-rules/{rule_id}", ctx.obj["profile"])
    click.echo(f"✓ Rule {rule_id} deleted")


# ═══════════════════════════════════════════════════════════════════════════════
# VPC PEERING & BGP (Networking extensions)
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("vpc-peering")
@click.pass_context
def vpc_peering(ctx):
    """VPC peering between routers"""


@vpc_peering.command("list")
@click.pass_context
def vpc_peering_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['network']}/vpc-peerings", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"], ["id", "name", "requester_router_name", "accepter_router_name", "status"])


@vpc_peering.command("create")
@click.argument("name")
@click.option("--requester", required=True)
@click.option("--accepter", required=True)
@click.pass_context
def vpc_peering_create(ctx, name, requester, accepter):
    payload = {"name": name, "accepter_router_id": accepter}
    data = _api("post", f"{DEFAULT_URLS['network']}/routers/{requester}/peering", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@vpc_peering.command("show")
@click.argument("peering_id")
@click.pass_context
def vpc_peering_show(ctx, peering_id):
    data = _api("get", f"{DEFAULT_URLS['network']}/vpc-peerings/{peering_id}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@vpc_peering.command("delete")
@click.argument("peering_id")
@click.pass_context
def vpc_peering_delete(ctx, peering_id):
    _api("delete", f"{DEFAULT_URLS['network']}/vpc-peerings/{peering_id}", ctx.obj["profile"])
    click.echo(f"✓ VPC peering {peering_id} deleted")


@cli.group("bgp-peer")
@click.pass_context
def bgp_peer(ctx):
    """BGP peer management for VPC routing"""


@bgp_peer.command("list")
@click.pass_context
def bgp_peer_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['network']}/bgp-peers", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"], ["id", "name", "router_id", "peer_ip", "local_as", "remote_as", "status", "status_reason", "outer_ip"])


@bgp_peer.command("create")
@click.argument("name")
@click.option("--router", "router_id", required=True)
@click.option("--peer-ip", required=True)
@click.option("--local-as", type=int, required=True)
@click.option("--remote-as", type=int, required=True)
@click.option("--auth-password")
@click.option("--advertised-prefix", "advertised_prefixes", multiple=True)
@click.pass_context
def bgp_peer_create(ctx, name, router_id, peer_ip, local_as, remote_as, auth_password, advertised_prefixes):
    payload = {"name": name, "router_id": router_id, "peer_ip": peer_ip, "local_as": local_as, "remote_as": remote_as}
    if auth_password: payload["auth_password"] = auth_password
    if advertised_prefixes: payload["advertised_prefixes"] = list(advertised_prefixes)
    data = _api("post", f"{DEFAULT_URLS['network']}/bgp-peers", ctx.obj["profile"], json=payload)
    _output(data, ctx.obj["fmt"])


@bgp_peer.command("show")
@click.argument("peer_id")
@click.pass_context
def bgp_peer_show(ctx, peer_id):
    data = _api("get", f"{DEFAULT_URLS['network']}/bgp-peers/{peer_id}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@bgp_peer.command("delete")
@click.argument("peer_id")
@click.pass_context
def bgp_peer_delete(ctx, peer_id):
    _api("delete", f"{DEFAULT_URLS['network']}/bgp-peers/{peer_id}", ctx.obj["profile"])
    click.echo(f"✓ BGP peer {peer_id} deleted")


@bgp_peer.command("sync-config")
@click.argument("peer_id")
@click.pass_context
def bgp_peer_sync_config(ctx, peer_id):
    data = _api("post", f"{DEFAULT_URLS['network']}/bgp-peers/{peer_id}/sync-config", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


# ═══════════════════════════════════════════════════════════════════════════════
# VPNAAS (IPsec VPN)
# ═══════════════════════════════════════════════════════════════════════════════
@cli.group("vpn")
@click.pass_context
def vpn(ctx):
    """IPsec Site-to-Site VPN management"""


@vpn.group("ikepolicy")
@click.pass_context
def vpn_ikepolicy(ctx):
    """IKE Policy management"""


@vpn_ikepolicy.command("list")
@click.pass_context
def vpn_ikepolicy_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['network']}/vpn/ikepolicies", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"], ["id", "name", "auth_algorithm", "encryption_algorithm", "phase1_negotiation_mode", "pfs"])


@vpn_ikepolicy.command("create")
@click.argument("name")
@click.option("--auth-algo", default="sha256")
@click.option("--enc-algo", default="aes-256")
@click.option("--pfs", default="group14")
@click.pass_context
def vpn_ikepolicy_create(ctx, name, auth_algo, enc_algo, pfs):
    body = {"name": name, "auth_algorithm": auth_algo, "encryption_algorithm": enc_algo, "pfs": pfs}
    data = _api("post", f"{DEFAULT_URLS['network']}/vpn/ikepolicies", ctx.obj["profile"], json=body)
    _output(data, ctx.obj["fmt"])


@vpn_ikepolicy.command("delete")
@click.argument("policy_id")
@click.pass_context
def vpn_ikepolicy_delete(ctx, policy_id):
    _api("delete", f"{DEFAULT_URLS['network']}/vpn/ikepolicies/{policy_id}", ctx.obj["profile"])
    click.echo(f"✓ IKE Policy {policy_id} deleted")


@vpn.group("ipsecpolicy")
@click.pass_context
def vpn_ipsecpolicy(ctx):
    """IPsec Policy management"""


@vpn_ipsecpolicy.command("list")
@click.pass_context
def vpn_ipsecpolicy_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['network']}/vpn/ipsecpolicies", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"], ["id", "name", "auth_algorithm", "encryption_algorithm", "pfs", "transform_protocol"])


@vpn_ipsecpolicy.command("create")
@click.argument("name")
@click.option("--auth-algo", default="sha256")
@click.option("--enc-algo", default="aes-256")
@click.option("--pfs", default="group14")
@click.pass_context
def vpn_ipsecpolicy_create(ctx, name, auth_algo, enc_algo, pfs):
    body = {"name": name, "auth_algorithm": auth_algo, "encryption_algorithm": enc_algo, "pfs": pfs}
    data = _api("post", f"{DEFAULT_URLS['network']}/vpn/ipsecpolicies", ctx.obj["profile"], json=body)
    _output(data, ctx.obj["fmt"])


@vpn_ipsecpolicy.command("delete")
@click.argument("policy_id")
@click.pass_context
def vpn_ipsecpolicy_delete(ctx, policy_id):
    _api("delete", f"{DEFAULT_URLS['network']}/vpn/ipsecpolicies/{policy_id}", ctx.obj["profile"])
    click.echo(f"✓ IPsec Policy {policy_id} deleted")


@vpn.group("connection")
@click.pass_context
def vpn_connection(ctx):
    """VPN Site Connection management"""


@vpn_connection.command("list")
@click.pass_context
def vpn_connection_list(ctx):
    data = _api("get", f"{DEFAULT_URLS['network']}/vpn/site-connections", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"], ["id", "name", "router_id", "peer_address", "peer_cidrs", "status", "status_reason"])


@vpn_connection.command("create")
@click.argument("name")
@click.option("--router", "router_id", required=True)
@click.option("--peer-address", required=True)
@click.option("--peer-id", required=True)
@click.option("--peer-cidr", "peer_cidrs", multiple=True, required=True)
@click.option("--psk", required=True)
@click.option("--ikepolicy", "ikepolicy_id", required=True)
@click.option("--ipsecpolicy", "ipsecpolicy_id", required=True)
@click.pass_context
def vpn_connection_create(ctx, name, router_id, peer_address, peer_id, peer_cidrs, psk, ikepolicy_id, ipsecpolicy_id):
    body = {
        "name": name,
        "router_id": router_id,
        "peer_address": peer_address,
        "peer_id": peer_id,
        "peer_cidrs": list(peer_cidrs),
        "psk": psk,
        "ikepolicy_id": ikepolicy_id,
        "ipsecpolicy_id": ipsecpolicy_id,
    }
    data = _api("post", f"{DEFAULT_URLS['network']}/vpn/site-connections", ctx.obj["profile"], json=body)
    _output(data, ctx.obj["fmt"])


@vpn_connection.command("show")
@click.argument("conn_id")
@click.pass_context
def vpn_connection_show(ctx, conn_id):
    data = _api("get", f"{DEFAULT_URLS['network']}/vpn/site-connections/{conn_id}", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])


@vpn_connection.command("delete")
@click.argument("conn_id")
@click.pass_context
def vpn_connection_delete(ctx, conn_id):
    _api("delete", f"{DEFAULT_URLS['network']}/vpn/site-connections/{conn_id}", ctx.obj["profile"])
    click.echo(f"✓ VPN site connection {conn_id} deleted")


@vpn_connection.command("config")
@click.argument("conn_id")
@click.pass_context
def vpn_connection_config(ctx, conn_id):
    data = _api("post", f"{DEFAULT_URLS['network']}/vpn/site-connections/{conn_id}/config", ctx.obj["profile"])
    _output(data, ctx.obj["fmt"])
