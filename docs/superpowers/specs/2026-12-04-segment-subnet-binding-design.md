# Design: bind subnets to network segments (routed provider networks)

Date: 2026-12-04. Status: approved.

## Intent

A network segment today only adds a localnet port. A subnet cannot belong to a segment, so a network cannot span places
that are separate L2 domains (racks, rooms), each with its own VLAN and address range. This design binds a subnet to a
segment: a server gets an address from the segment its compute node reaches, and the scheduler only places or moves it
where its addresses still work. Routing between the segments is done by the physical network.

## Approaches

| | What it is | Trade-off |
|---|---|---|
| **A. Subnet bound to a segment** (chosen as the proposal) | One network, one segment per L2 domain, one subnet per segment; the host decides the subnet | The Neutron model; touches networking, compute scheduling and the CLI |
| B. One network per L2 domain, scheduler check only | No binding; a server is refused a node that does not reach its network's physical network | Smaller, but the user must pick the network that fits, and there is no single network to ask for |
| C. Deferred address allocation | A port has no address until it is bound to a host, as in Neutron | Most faithful; needs port binding states and updates on every move, far more than the need |

A is proposed. B does not give what was asked (binding a segment to a subnet). C can be added later if ports made by hand
without a host become a need.

## How it behaves

An operator, on a network with two VLAN segments on `rack1` and `rack2`:

```
cloudx network-segment create --network net1 --type vlan --physical-network rack1 --segmentation-id 101
cloudx network-segment create --network net1 --type vlan --physical-network rack2 --segmentation-id 102
cloudx subnet create net1-r1 --network net1 --cidr 10.1.0.0/24 --gateway 10.1.0.1 --segment <segment 1>
cloudx subnet create net1-r2 --network net1 --cidr 10.2.0.0/24 --gateway 10.2.0.1 --segment <segment 2>
```

A user creates a server on `net1` as before. It gets a 10.1.0.x address if it lands on a rack1 node and a 10.2.0.x
address on a rack2 node.

### Rules for a bound subnet

- `POST /subnets` takes an optional `segment_id`, admin only (403).
- The segment belongs to the same network and is `flat` or `vlan` (400 for `geneve`).
- The network is not external (400). IPv4 only: an IPv6 subnet cannot be bound, nor added to a network that has bound
  subnets (400).
- All or none: a network's subnets are either all bound or all unbound (409). An existing subnet cannot be bound later.
- One subnet per segment (409).
- The flat and VLAN segments of a routed network, bound or not, use different physical networks (409, on binding and on
  adding a segment), because each makes a localnet port and a node may reach only one of them.
- A segment with a bound subnet cannot be deleted (409).
- A CloudX router cannot take an interface on a bound subnet (409), so there are no floating IPs on these networks.
- `segment_id` is shown on a subnet to an admin, `null` to others, as `segments` is on a network.

### Which nodes reach a segment

networking-api reads the chassis in the OVN southbound database: a node reaches a segment when its
`ovn-bridge-mappings` names the segment's physical network. A node that maps the physical networks of two segments of one
network (bound or not) is not used for that network and is logged: OVN does not allow that. Nodes are matched to compute hosts by short
host name.

A new internal endpoint answers, for a list of networks and a list of ports, which hosts satisfy all of them:
`null` when none of them is routed (no restriction), else a list. For a network it counts only segments whose subnet has
a free address. For a port it is the segment of the port's subnet.

### Ports

`POST /ports` takes an optional `host`. Only an administrator, or a service holding the internal token (compute-api,
acting for the user), may name it: 403 otherwise, so a user cannot ask node by node which segment each one reaches
(added 2026-12-05). On a network with bound subnets:

- with `host`, the subnet is the one of the segment that host reaches; none reachable is 409;
- without `host`, a subnet must be named in `fixed_ips` (400 otherwise);
- both, and they disagree: 409.

### Compute

| Operation | What changes |
|---|---|
| Create a server | The networks' hosts are added to the scheduler's filters; the chosen host is sent with each port |
| Cold migrate, evacuate, unshelve, live migrate (also by instance HA and drain) | The target must reach the segments of all the server's ports; the address does not change |
| Attach a port to a running server | 409 when the server's host does not reach the port's segment |

A server with several NICs needs a host that satisfies all of them. A target named by an admin that does not qualify is
refused with the reason. No qualifying host is `No valid host was found`.

When networking-api cannot be asked, or it cannot read the southbound database for a routed network, the operation is
refused (503) rather than placed blindly. This is a new dependency for moves of any server. A 404 from an older
networking-api means no restriction.

### What stays as it is

The localnet port per segment already exists. DHCP options are per port, the config drive already writes the static
address, mask and gateway of the port's subnet, and security groups and QoS are per port. The gateway of a bound subnet
is a router of the operator's own network. There is no CloudX metadata route on these networks; guests are configured
from the config drive.

### CLI and dashboard

`cloudx subnet create --segment ID`, `segment_id` in `subnet show`, and `cloudx server port add --network N --subnet S`
(added 2026-12-05: a new port on a routed network needs a subnet). The dashboard does not change.

### Upgrade

A database migration adds `segment_id` to subnets. Upgrade networking-api and run its migration before compute-api.

## Not in this change

- IPv6 and more than one subnet per segment.
- Binding an existing subnet, external networks, floating IPs or CloudX routers on routed networks.
- Changing a server's address to move it to another segment.
- Address inventory in placement. Two builds racing for the last address of a segment: one fails.
- Checking that the physical network really routes between the segments.
- A dashboard form for the binding.

## Testing

Unit tests for the rules, the host answer (including a node mapping two segments and an unreadable southbound database),
port creation, and each compute operation's filter.

A lab check needs two compute nodes with different bridge mappings and a gateway routing between two VLANs. The current
lab has neither; setting that up on the Proxmox host is a separate decision. The OVN behaviour this relies on (two
localnet ports on one logical switch, one segment per node) is documented in the
[Neutron OVN routed provider networks guide](https://docs.openstack.org/neutron/latest/admin/ovn/routed_provider_networks.html)
and has not been tried here.
