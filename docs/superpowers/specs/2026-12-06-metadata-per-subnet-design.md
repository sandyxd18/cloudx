# Metadata on every IPv4 subnet (localport, step 2)

Date: 2026-12-06. Status: approved by Sandy on 2026-12-06, built on branch `feat/metadata-per-subnet`.
Follows `2026-12-05-metadata-multinode-design.md` (step 1, PR #197).

## Why

Step 1 gives a network one metadata port, with an address of its first IPv4 subnet with DHCP. A guest can only reach a
metadata address in its own subnet, so guests on a second IPv4 subnet of the same network, and every guest on a routed
network (one subnet per segment, step 1 skipped those networks), have no metadata in `localport` mode.

## Goals

- Every IPv4 subnet with DHCP, also segment-bound subnets of routed networks, gets a metadata address and the DHCP route
  through it, in `localport` mode.
- A rolling upgrade keeps working in either order: an agent of step 1 against a networking-api of step 2 and the other
  way round degrade, never break what works today.
- Non-goals: IPv6 metadata, external networks, switching the default to `localport`.

## Approaches

1. **One metadata port per subnet** (chosen by Sandy, 2026-12-06): each IPv4 subnet with DHCP gets its own localport
   with an address of that subnet; the agent plugs all ports of a network into that network's namespace, one veth each.
   No change to the data model or IPAM, no migration.
2. One metadata port per network with an address per subnet (Neutron's way): one veth per network, but a new table for
   the extra addresses, IPAM reading it, and a migration.

## Design

**networking-api**

- The metadata port belongs to a subnet: `subnet_id` names it. New ports are named `meta-<subnet id>` (port name =
  logical port); the step-1 ports keep `meta-<network id>` and go on serving their subnet. `device_id` stays
  `ovnmeta-<network id>` for all ports of a network, `device_owner` `network:distributed`.
- `ensure_metadata_ports(db, network)` makes a missing port for every IPv4 subnet with a DHCP row of a non-external
  network, routed networks included, and sets each subnet's route through its own port's address. Subnet create
  ensures the new subnet's port; subnet delete removes only that subnet's port (no take-over by another subnet any more).
  Start-up bootstrap and the switch back to `router` work per port as now.
- `POST /internal/metadata/networks` keeps its answer shape, one item per metadata port (`network_id`, `name`, `mac`,
  `ip`, `prefixlen`), so a network can now appear more than once.

**Agent**

- Groups the items by network: the namespace of a network holds one veth per metadata port, named after the port
  (`mo-`/`mi-` + first 11 hex of the id in the port name, so a step-1 port keeps the names it has now), each with its
  MAC and address; `169.254.169.254/32` on `lo` and one listening socket per namespace, as now. A change in a network's
  port set rebuilds that namespace.
- Every OVS interface it adds gets `external_ids:cloudx-metadata=<namespace>`; removing a namespace deletes the OVS ports
  with that tag, and at start all tagged ports and all `cxmeta-` namespaces go (plus the step-1 name `mo-<network>`, for
  interfaces made before the tag).

**Rolling upgrade**

- New agent, old networking-api: one item per network, as step 1. Works as now.
- Old agent, new networking-api: a network with two ports gives it two items; it plugs one of them (the last), so one
  subnet is served, as in step 1 for the first subnet, or another one. Upgrading the agents first (the documented order)
  avoids it.

## Tests

- Unit: a second IPv4 subnet gets its own port and route; deleting it removes only its port; a routed network gets one
  port per bound subnet; the bootstrap fills the missing ports of existing networks, also next to a step-1 port; the
  internal endpoint lists all ports of a network; the agent builds one namespace with two veths and tears down by tag;
  a network whose port set changes is rebuilt.
- Lab: a network with two IPv4 subnets and a guest on each, both read their own `instance-id`; a routed network on the
  lab with simulated segments if the existing setup allows it (as for PR #186), else unit tests only for routed.

## Left to the builder

Helper names, test layout, the exact OVS query for tagged interfaces.
