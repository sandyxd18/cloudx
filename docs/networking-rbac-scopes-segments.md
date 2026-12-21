# Address scopes, subnets from pools, network segments and RBAC policies

All four are in networking-api. Segments are admin-only; the others follow the usual project rules.

## Subnet pools and subnets taken from them

`POST /subnetpools` `{name, prefixes, default_prefixlen, min_prefixlen, max_prefixlen, shared, address_scope_id}` now checks the
prefixes (valid CIDRs, all of one IP version). `GET` shows `ip_version` and `address_scope_id`.

`POST /subnets` takes `subnetpool_id` (id or name of a pool the project can see) instead of a `cidr`:

| Body | Result |
|---|---|
| `{subnetpool_id}` | the first free block of the pool's `default_prefixlen` |
| `{subnetpool_id, prefixlen}` | the first free block of that length (400 outside the pool's min and max, or larger than every prefix; 409 when the pool is full) |
| `{subnetpool_id, cidr}` | that CIDR, if it lies inside a prefix and overlaps no subnet already taken from the pool (409) |

A subnet from an IPv4 pool with no gateway gets its first host as gateway. A pool with subnets cannot be deleted (409) or moved to
another address scope; a deleted subnet gives its block back. The subnet shows `subnetpool_id`.

## Address scopes

`/address-scopes` `{name, ip_version: 4|6, shared}` (`PUT` renames or changes `shared`; only the owning project or an admin).
A pool joins a scope with `address_scope_id` on create or `PUT /subnetpools/{id}`; its prefixes must match the scope's IP version
and overlap no other pool of the scope (409). A scope with pools cannot be deleted. A network shows `ipv4_address_scope` and
`ipv6_address_scope`: the scope its subnets' pools share, `null` when a subnet has no pool, no scope or another one.

### Scopes and NAT

A router gives an IPv4 subnet no SNAT when the subnet is in the same address scope as the router's external network: its servers
go out with their own addresses. Other subnets of the router keep their SNAT, and floating IPs and port forwarding work as before.

- The external network has a scope when all its subnets come from pools of one scope. Making or deleting a subnet there can change
  it, and the routers follow at once.
- The subnet's pool has to belong to the project that owns the scope. A project that only may use a shared scope can put a pool of
  its own in it, but the subnets of that pool keep their SNAT; otherwise it could send any source address to the outside.
- The outside needs a route back to these subnets, through the router's gateway address: a static route on the upstream router, or
  BGP ([bgp-dynamic-routing.md](bgp-dynamic-routing.md)). Without it replies do not arrive.

Releases before 2.0 gave every subnet SNAT. On upgrade networking-api removes the rows of subnets that are in the external
network's scope when it starts (`removed snat row ...` in its journal), so add the return routes first, or take the scope off.

## Network segments

`/segments` (admin) `{network, network_type: flat|vlan|geneve, physical_network, segmentation_id, name}`.

| Type | physical_network | segmentation_id | In OVN |
|---|---|---|---|
| `vlan` | required | 1-4094, required | localnet port `<network>-seg-<id8>`, `tag_request=<id>`, `network_name=<physical_network>` |
| `flat` | required | none | the same localnet port, untagged |
| `geneve` | none | optional, 1-16777215 | nothing (the overlay is what every network uses) |

A physical network and segmentation id can be used once across all networks (409); one flat segment per physical network. When
OVN refuses, nothing is stored. Deleting a segment or its network removes the port. A network shows its extra segments as
`segments` to an admin and `null` to everyone else.

The physical network must have an `ovn-bridge-mappings` entry on the chassis that should reach it; a segment does not create
the mapping.

## Routed provider networks (subnets bound to segments)

A network can span separate L2 domains (racks, rooms), each with its own VLAN or flat segment and its own IPv4 subnet. A
server gets an address of the segment its compute node reaches. The physical network routes between the segments; the
gateway of each subnet is a router there.

```bash
cloudx network create net1
cloudx network-segment create --network net1 --type vlan --physical-network rack1 --segmentation-id 101
cloudx network-segment create --network net1 --type vlan --physical-network rack2 --segmentation-id 102
cloudx subnet create net1-r1 --network net1 --cidr 10.1.0.0/24 --gateway 10.1.0.1 --segment SEGMENT_1_ID
cloudx subnet create net1-r2 --network net1 --cidr 10.2.0.0/24 --gateway 10.2.0.1 --segment SEGMENT_2_ID
```

Prerequisite: each compute node has an `ovn-bridge-mappings` entry for the physical network of exactly one segment of the
network. A node that maps two of them is not used for this network (networking-api logs it).

Rules (admin only):

- The segment belongs to the network and is `flat` or `vlan`; the network is not external; IPv4 only.
- A network's subnets are all bound or all unbound, one per segment, and an existing subnet cannot be bound later.
- The flat and VLAN segments of a routed network use different physical networks.
- A segment with a subnet cannot be deleted. A CloudX router takes no interface on a bound subnet, so there are no
  floating IPs and no metadata route: servers are configured from the config drive.

Placement: creating, cold migrating, live migrating, evacuating and unshelving a server choose only nodes that reach the
segments of all its ports, and the address never changes. Attaching a port to a running server whose node does not reach
the port's segment is refused. A port made by hand names its subnet (`fixed_ips`); an administrator may name a `host`
instead, which picks the subnet. To add a NIC to a running server, name a subnet of the segment its node reaches:

```bash
cloudx server port add SERVER --network net1 --subnet net1-r1
```

A subnet of another segment is refused at the attach (409). The port made for it stays: remove it with
`cloudx port delete`, as the command says.

Other services that place a port on a node do the same:

- **Containers** run only on a live container node that reaches a segment of the network (of the named `subnet_id`'s
  segment if one is given), and take the address of that node's segment. No such node: 409, nothing is made.
- **File shares**: the share network's port takes the address of the segment the file store node reaches; another
  segment's `subnet_id`, or a node that reaches none, is refused (409).
- **ALB load balancers** pick their node first, among nodes that reach a segment (of `vip_subnet_id`'s segment if given),
  and the VIP takes that node's segment. Failover moves an ALB only to a node of its VIP's segment; when none is alive the
  ALB goes to `ERROR` on its old node. While networking-api cannot answer, no ALB fails over, also on a plain network
  (load-balancer-api cannot tell whether its VIP is routed); it is tried again on the next pass.
- **NLB load balancers** (OVN) need `vip_subnet_id` on a routed network (400 without it). Clients and members on other
  segments reach the VIP through the physical network's router; this was not tested.

These services ask networking-api `GET /internal/segment-hosts` (`network`, `subnet` or `port`), which answers null for a
network that is not routed, so plain networks are placed as before. A networking-api without that route (older than these
services during a rolling upgrade) has no routed networks either, and its 404 counts as nothing routed.

Which node reaches what is read from the OVN southbound database. When it cannot be read, or compute-api cannot ask
networking-api, the operation is refused (503). This applies to every server create and move, routed or not, because
compute-api cannot know without asking.

Upgrade: install the new `cloudx-networking-api` and run its database migration (`cloudx-manage db sync`) before
upgrading compute-api.

Not covered: IPv6, more than one subnet per segment, changing a server's address to move it to another segment, address
counts in placement, a check that the physical network really routes, and a dashboard form.

Lab-tested 2026-12-04 with OVN 24.03 and two compute nodes. The segments were simulated with OVS bridges inside the compute
nodes, joined by VXLAN, with a network namespace as the router; no real VLAN on a switch was used. Passed: the rules above,
the address per node and from the config drive, traffic between segments, cold and live migration refused across segments and
allowed within one, `host drain --move-volumes` skipping a server before copying, ports made by hand and attached to a
running server, a segment no node reaches, and moves refused while networking-api was down (the message can then be the load
balancer's own 503, because an earlier request to networking-api fails first). Not tested: evacuation, instance HA, unshelve,
a flat segment, and a southbound database that cannot be read.

## RBAC policies

`/rbac-policies` `{object_type, object_id, action, target_project}`. `object_type` is `network` (the default), `qos_policy`,
`subnetpool`, `address_scope` or `security_group`; `object_id` is an id or a name:

- `access_as_shared`: `target_project` (a project id, or `*` for all) may see the network and create ports on it. A `*` entry also
  makes the network show `"shared": true`.
- `access_as_external`: only on an external network. An external network with no such entry stays open to everyone, as before; once it
  has one, only the owner, an admin, and the targets (or everyone, for `*`) see it.

Only the owner of the network or an admin creates, changes (`PUT` `{target_project}`) or deletes entries (403 otherwise; 404 for a
network the caller cannot see). Removing or moving an `access_as_shared` entry is refused (409) while its target project has ports
on the network and no other entry or the `shared` flag still covers that project. The owner, the target and an admin list and show
the entries. Deleting a network removes its entries.

Seeing a network, through an entry or because it is external, is not owning it: changing it, deleting it and making subnets on it
is for its project and an admin (403). Releases before 2026-12 let every project that saw a network do all three.

### QoS policies, subnet pools, address scopes and security groups

Only `access_as_shared` applies to these (`access_as_external` is for networks: 400). It is the targeted form of the `shared` flag:
the target project (or every project, for `*`) sees the object in its list and by id or name, and can use it, without the object
showing `"shared": true`.

| Object | What the target project can do with it |
|---|---|
| `qos_policy` | attach it to a port, a network, a floating IP or a router, and read its rules; not change the rules or delete it |
| `subnetpool` | create a subnet from it (`subnetpool_id`); not change or delete it |
| `address_scope` | put its own subnet pool in it; not change or delete it |
| `security_group` | read its rules and put it on its own ports, **by id**; not change the rules or delete it |

Changing a shared object stays with its owner and admins, as with the `shared` flag. Removing or moving an entry is refused (409)
while its target project still uses the object (a port, network, floating IP or router with the policy; a subnet from the pool; a
pool in the scope; a port with the security group) and no other entry, `*` entry or the `shared` flag covers that project. Deleting the object removes its entries.

About a shared security group:

- A name always means a group of the caller's own project, so a shared group called `default` is never picked by accident.
- Its owner's rule changes take effect on the ports of every project that uses it.
- A rule with the group itself as `remote_group_id` lets all its members reach each other, those of the other projects included.
- The owner sees how many ports of other projects use the group (when it cannot be deleted, and in `GET /security-groups/{id}/ovn` as
  `other_projects_ports`), not which.

Limits: security groups have no sharing at all (no `shared` flag), so they are not offered. The subnets of a network shared this way
stay hidden from the other project, as with the `shared` flag (so a project cannot attach another project's subnet to its router).

## CLI

```
cloudx address-scope create scope-a --ip-version 4 --shared
cloudx subnet-pool create pool-a --prefix 10.0.0.0/8 --default-prefixlen 24 --address-scope scope-a
cloudx subnet-pool set-address-scope POOL_ID scope-a      # or unset-address-scope POOL_ID
cloudx network-segment create --network net1 --type vlan --physical-network physnet1 --segmentation-id 100
cloudx network-segment list --network net1
cloudx rbac create --network net1 --action access_as_shared --target-project '*'
cloudx rbac create --qos-policy gold --target-project PROJECT_ID      # also --subnet-pool, --address-scope, --security-group
cloudx rbac list
```

`cloudx subnet-pool delete` and `rbac delete` take the id of the object; `network-segment delete` takes the id or the
name (a name two segments share is refused with 409: use the id). Subnets are made from a pool with the
API (`subnetpool_id`); the dashboard and `cloudx subnet create` do not offer that yet.

