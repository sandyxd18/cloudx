# Metadata on more than one node

Date: 2026-12-06 (overnight run). Status: approved by Sandy on 2026-12-06 (see "Decisions"), being built on branch
`feat/metadata-localport`. Written by Claude under the overnight rules Sandy set on 2026-12-05 (package D).

## Why

A guest asks `http://169.254.169.254/` for its metadata, keys and user-data. On a multi-node cloud this has never worked:
on the 8-node HA lab every guest times out (test A4, 2026-10-28, and again on 2026-12-05), and guests are configured from
the config drive only.

How the path works today (`docs/metadata-proxy.md`):

1. networking-api adds a static route `169.254.169.254/32 -> PROVIDER_HOST_IP` to a router when an interface is added
   (only when `INTERNAL_VIP_ADDRESS` is set).
2. The request leaves through the router's gateway on the provider network to that one host, where an `iptables` rule
   redirects port 80 to `metadata-proxy` on 8776; the host needs a route back to every VM subnet through the router
   (`setup-metadata-route.sh`, run by hand).
3. The router must not translate the source address, so every NAT row lists the `cloudx_metadata` address set as
   `exempted_ext_ips`.
4. `metadata-proxy` finds the VM by its source address alone (`GET /ports`, all ports) and refuses (404) when two VMs
   hold that address.

What breaks with more than one node, or is fragile anyway:

- It depends on one host with a provider address, set up by hand, and on the router's gateway chassis reaching it.
- A network without a router, and a routed network (no router interface on a bound subnet), have no path at all.
- Overlapping address ranges between projects, which are normal, turn metadata off for those VMs.
- Every request walks all ports of the cloud (`GET /ports`).

## Goals

- Every guest on any compute node reaches metadata, with or without a router, without host routes or iptables rules.
- The VM is identified by (network, address), so overlapping ranges in different networks work.
- The request is answered on the node the guest runs on; no single node is in the path.
- Non-goals: IPv6 metadata (`fe80::a9fe:a9fe`), metadata on routed networks in the first step, changing metadata-api.
- Anti-goal: a guest must never be able to read another guest's metadata, also not by forging headers or addresses.

## Approaches

1. **A metadata port per network, served on every compute node (the model of Neutron's `ovn-metadata-agent`).**
   networking-api gives each network an OVN `localport` with an address of its subnet. A `localport` exists on every
   chassis and its traffic never leaves the node. An agent on each compute node plugs that port, inside a network
   namespace per network, for the networks that have a VM on the node, and answers `169.254.169.254:80` there. Guests
   get a host route to `169.254.169.254` via the metadata port's address (DHCP option 121). The agent knows the network
   from the namespace, so (network, source address) names exactly one port. Recommended.
2. **Keep the router path and make it highly available.** A provider address, the iptables rule and the host routes on
   every gateway chassis, kept in step with gateway failover. Still needs a router and SNAT exemptions, still cannot tell
   overlapping addresses apart, and adds per-router host state on the gateway nodes. Not recommended.
3. **Config drive only.** Document that multi-node clouds have no metadata service and drop the route. Cheapest; cloud-init
   and CirrOS already read the config drive here. But a config drive is fixed at boot: no password retrieval
   (`os-server-password`), no vendor data changes, and some images only look at `169.254.169.254`. A fallback, not a fix.

## Design (approach 1)

### networking-api

- **Metadata port.** For every network with an IPv4 subnet that has DHCP enabled, a port `meta-<network id>`,
  `device_owner = network:distributed` (as Neutron), type `localport`, with one address of that subnet taken from the pool
  like any port (shown in the port list, counted against no quota). Made when the first such subnet is created, removed
  with the network. An existing network gets it at networking-api start (the same start-up hooks as the SNAT cleanup), so
  an upgrade needs no command.
- **Route to the guest.** The subnet's `DHCP_Options` gain `classless_static_route = {169.254.169.254/32,<meta ip>,
  0.0.0.0/0,<gateway>}` (without the default route when the subnet has no gateway). RFC 3442: a client that gets option
  121 ignores option 3, so the default route must be in it. Guests that renew their lease pick it up; running guests that
  never renew keep today's behaviour.
- **Router path removed** once the agent is everywhere: no static route on routers, the `cloudx_metadata` exemptions can
  stay harmless until a later release removes them.
- **Lookup by network.** `GET /internal/ports/by-address?network=<id>&ip=<addr>` answers the one port (with its device),
  instead of the proxy walking every port.

### On each compute node: the metadata agent

The existing `cloudx-metadata-proxy` package already runs on compute nodes (lab LOG, 2026-10-28). It becomes the agent:

- **Which networks.** Every few seconds it reads which logical ports are bound to this chassis (OVN southbound
  `Port_Binding` rows whose `chassis` is this node; networking-api already reads the southbound `Chassis` table for routed
  networks), and so which networks have a VM here. For each such
  network it makes a namespace `cxmeta-<first 8 of the network id>`, a veth pair whose outer end is an OVS port on `br-int`
  with `external_ids:iface-id=meta-<network id>`, the metadata port's MAC and address on the inner end, and
  `169.254.169.254/32` on it too. A network with no VM left on the node loses its namespace.
- **Serving.** One process, no haproxy: for each namespace it opens a listening socket on `169.254.169.254:80` inside
  that namespace (`setns` on a helper thread while the socket is created, then served from the main loop). A request is
  answered by looking up (network of that socket, source address) and forwarding to metadata-api with `X-Port-ID`,
  `X-Instance-ID` and `X-Internal-Token`, as the proxy does today. A request whose address no port of that network holds
  gets 404.
- **Security.** The namespace has no route anywhere but the guest's subnet; the guest cannot reach the host. Identity
  comes from the socket's network and the packet's source address; OVN port security already stops a guest from sending
  with another port's address. Nothing the guest sends (headers, query) names the VM, as today.

### Rolling upgrade and switch

A setting `metadata_mode = router | localport` in networking-api, `router` by default in the first release. With
`localport`, networking-api makes the metadata ports and DHCP routes; agents serve whatever metadata ports exist, so they
can be upgraded first. Switching back removes the DHCP route; the ports may stay.

## Decisions (Sandy, 2026-12-06)

1. Approach 1: a metadata port per network and an agent on each compute node.
2. `localport` is opt-in for a release: `metadata_mode = router` stays the default.
3. With `localport` on, every IPv4 subnet with DHCP gets the route, existing subnets too (guests pick it up at their
   next lease renewal).

## Spike on the 8-node lab (2026-12-06)

Done by hand on demo-net (10.10.0.0/24) and vm-a on comp02, then removed again:

- A `localport` LSP with `02:cc:00:00:00:fa 10.10.0.250`, a namespace with a veth whose outer end is on `br-int` with
  `external_ids:iface-id` = the LSP name, the inner end holding the MAC and `10.10.0.250/24`, and `169.254.169.254/32`
  on the namespace's `lo`: a guest with a route `169.254.169.254 via 10.10.0.250` got the answer of a server listening
  on `169.254.169.254:80` inside the namespace.
- `ovn-nbctl set DHCP_Options <uuid> 'options:classless_static_route="{169.254.169.254/32,10.10.0.250, 0.0.0.0/0,10.10.0.1}"'`
  is accepted by OVN 24.03.8.
- CirrOS 0.6.2 runs `dhcpcd`, not `udhcpc`. After `dhcpcd -n eth0` it had the route to `169.254.169.254` via the
  metadata address and kept its default route via `10.10.0.1`.

## Choices made while building (Claude, 2026-12-06)

- **Which networks an agent serves.** Instead of reading the southbound `Port_Binding` table, the agent reads the
  `iface-id` of the interfaces on its own `br-int` (what ovn-controller binds on this chassis) and asks networking-api
  `POST /internal/metadata/networks {"ports": [...]}` for the metadata ports of their networks. No southbound access is
  needed on compute nodes.
- **Its own process.** metadata-proxy runs under gunicorn with two workers, so the agent cannot live in it: it is a
  separate unit `cloudx-metadata-agent`, shipped in the metadata-proxy package and started with it (as the noVNC proxy
  is with compute-worker).
- **The port.** `name = logical port = meta-<network id>`, `device_owner = network:distributed`,
  `device_id = ovnmeta-<network id>`, in the network's project, no security groups, no port security. Not counted
  against the port quota; a user cannot delete it (409), it goes with its subnet.
- **One subnet per network.** The port takes its address from the network's first IPv4 subnet with DHCP, and that
  subnet gets the route. Further IPv4 subnets of the same network have no metadata in this step (config drive only).
- **Switch back.** At start in `router` mode networking-api removes the metadata route from every DHCP row that has
  it; the ports stay until their subnet goes.

## Tests (when built)

- Unit: metadata port made and removed with the network and at start for existing networks; DHCP option 121 with and
  without a gateway; lookup by (network, address) with the same address in two networks; the agent's namespace set
  follows the bound ports; a request from an address no port holds gets 404.
- Lab (8-node): CirrOS and Ubuntu guests on both compute nodes, with and without a router, in two projects with the same
  CIDR, read their own `meta-data/instance-id` and only their own; live migration keeps metadata working on the target;
  an agent restart; the router path no longer needed (no route on the routers, no host route on any node).

## Open questions

- Answered by the spike: CirrOS applies option 121 (it runs `dhcpcd`), and the `ovn-nbctl` quoting is the one above.
- Routed networks need one metadata address per segment; left for a second step.
