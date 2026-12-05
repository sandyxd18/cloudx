# OVN objects named by ID: networks and routers

Date: 2026-12-05. Status: approved by Sandy 2026-12-05, implemented on branch fix/port-names.

## Why

A CloudX network or router name is unique within its project only. The same name is also the name of the network's
OVN logical switch and the router's OVN logical router, and OVN has one namespace for the whole cloud. Two projects
that pick the same name therefore end up with one OVN object between them, and what one project does to it reaches the
other project. Ports had the same flaw; on branch `fix/port-names` a new port's logical switch port is `port-<id>`.
This design does the same for networks and routers.

## Goals

- The OVN name of a network or router comes from its ID, never from a name a user chose.
- Existing networks and routers keep working with the OVN objects they have. No change in OVN on upgrade.
- Nothing visible changes for users: the API, CLI and dashboard keep the names users gave.

Non-goals: renaming existing OVN objects; making names unique across projects (option 2, rejected by Sandy
2026-12-05); changing other OVN names that are already built from IDs (security group port groups, QoS rows, DHCP
options, VPN switches `vpn-<id>`, peering ports, load balancer listeners).

## Approaches

1. **OVN objects named by ID** (chosen by Sandy, 2026-12-05). Matches what Neutron does. No user-visible change.
2. Names unique across the cloud: a name another project uses is refused. Small change, but it tells users which
   names other projects use, lets one project block a name for all, and needs existing duplicates found at upgrade.

## Design

**Names.** A new network's logical switch is `net-<id>`, a new router's logical router is `router-<id>`. Both are
stored in a new nullable column `ovn_name` on `networking_networks` and `networking_routers`. The models get a property
that every OVN call uses, as `Port.ovn_name` already does:

```python
@property
def ovn_name(self) -> str:   # on Network and Router
    return self.ovn_name_column or self.name   # NULL: made before, or by a networking-api that predates the column
```

Networks and routers cannot be renamed (no name in `NetworkUpdate` / `RouterUpdate`), so for every existing row the OVN
object is named exactly as the row. The migration (`networking_0012`) adds the columns and fills them with `name` for
existing rows; the fallback covers rows made by an old networking-api during a rolling upgrade.

**Names derived from them** follow automatically, as they are built from the switch or router name: the localnet port
`<ovn_name>-localnet`, segment ports `<ovn_name>-seg-<id8>`, router gateway ports `lrp-/lsp-<ovn_name>-external`,
router routes, NAT rows, metadata NAT exemption, BGP routes, VPN transit ports, peering routes, DNS records
(`external_ids:ls`), and a port's stored `logical_switch_name`.

**Router interfaces** become `lrp-<router ovn_name>-<subnet id>` / `lsp-...` for new interfaces (today the subnet
*name*, which is also per project: two subnets of the same name on one router collide). Existing interfaces keep the
names stored in `networking_router_interfaces`; delete already goes by the stored names.

**Every place that uses `network.name` or `router.name` in an OVN command** switches to `ovn_name`. About 55 call sites
in networking-api (l3, floating IPs, routing/peering, VPN, BGP agent, ports, segments, QoS, port forwarding, bootstrap,
reconciler). Error messages and API output keep the user's name.

**Other services.** The load balancer (`vip_switch`) and file share networks (`switch`) take the switch name from
`GET /networks/<id>`: they use `ovn_name`, falling back to `name` when talking to an older networking-api. Values
stored for existing load balancers and share networks are already right and stay.

**API.** `GET /networks/<id>` and `GET /routers/<id>` show `ovn_name`, so operators can find the object in OVN
(troubleshooting docs say `lrp-<router>-external`; they will say to read `ovn_name`).

**Reconciler.** `reconciler.py` looks OVN objects up by name. It is not started anywhere today, but it is changed to
use `ovn_name` so it cannot mark ID-named networks as missing if it is ever enabled.

**Operator script.** `scripts/fix-localnet-flow.sh` builds the localnet port from the network name, but it is not part
of the repository (a local file), so it is left alone. Operators find a provider network's switch in `ovn_name`
(docs/ovn.md, "Names in OVN").

## Upgrade

1. `cloudx-manage db sync` (adds and fills the columns).
2. Upgrade networking-api on all controllers before creating networks or routers. An old networking-api handling a
   network made by a new one would use its name and miss the OVN object. The release notes say so, as for PR #186.
3. Load balancer and file store services can follow in any order (fallback to `name`).

## Tests

- Two projects create a network with the same name: two logical switches; deleting one leaves the other and its ports.
- Same for routers, including gateway set/clear, interfaces, routes and floating IPs.
- A port on a network goes into that network's switch, also on a network shared by another project.
- Segments, localnet, VPN gateway and BGP routes use the router's or network's `ovn_name`.
- Legacy rows (`ovn_name` NULL) keep using their name; the migration fills existing rows and adds nothing to OVN.
- Load balancer and file share take `ovn_name`, and `name` from an older networking-api.

## Lab test

On the 8-node lab, with two member accounts as in the 2026-12-05 probe: same network name, same router name, same port
name in two projects; then the regular path (server create, floating IP, router gateway, metadata, routed network,
load balancer) on new and on existing networks and routers after the upgrade.

## Left to the builder

Exact column name (`ovn_name` in the API, a different attribute name in the model if the property needs it), helper
names, and test file layout.
