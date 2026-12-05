# A gateway address of its own for every router

Date: 2026-12-05. Status: approved by Sandy 2026-12-05, implemented on branch fix/router-snat-segment-delete (same PR as
the SNAT and segment fixes).

## Why

Every router with a gateway on an external network takes the same address there: the one just below the network's
allocation pool (`allocation_start - 1`), or the upstream gateway address when the network has no pool
(`_router_external_ip`). Two routers on one external network therefore put two router ports with one IP on the same
segment, and the SNAT traffic of one router can come back to the other. Found on the 8-node lab on 2026-12-05 (two
routers both SNAT to 172.22.0.99); the effect on traffic follows from that and is not yet shown on the lab.

## Approaches

1. **Each router takes an address from the external pool, as a floating IP does** (chosen by Sandy, 2026-12-05). What
   Neutron does: the router's gateway port gets a fixed IP on the external subnet.
2. Keep one shared address: not workable, two ports answer for one IP.

For existing routers Sandy chose (2026-12-05) to leave them as they are on upgrade; a router gets an address of its own
when its gateway is cleared and set again.

## Design

**Stored address.** A nullable column `external_ip` on `networking_routers`. `set-gateway` allocates it from the
external network's pool and stores it; `clear-gateway` sets it to NULL (the address goes back to the pool), as does
deleting the router. A helper `router_external_ip(db, router)` returns the stored address and, when it is NULL on a
router with a gateway (made by an older networking-api during a rolling upgrade), the address computed as today.

**Every reader uses the helper:** gateway port, SNAT rows (set-gateway, add-interface), QoS router target, BGP agent
and BGP peer config (`router_ext_ip`), and the router's `external_gateway_info.external_fixed_ips`, which today shows
the upstream gateway address instead of the router's.

**One allocator for the external pool.** `allocate_external_ip(db, network)` in `ipam.py` walks the pool as the floating
IP allocator does now (bounds from `allocation_bounds_for_network`) and skips: the upstream gateway, floating IPs, router
gateway addresses (stored, and the computed shared address while legacy routers use it), VPN gateway and BGP speaker
outer addresses. Floating IPs and routers use it. The VPN/BGP outer allocator (`_allocate_outer_ip`) keeps its own
range (pool start to the end of the CIDR) but also skips router gateway addresses, which today it does not; the
floating IP allocator today skips no VPN or BGP address.

**Networks without a pool.** When the external network's subnet has no allocation pool, routers keep today's behaviour
(they take the upstream gateway address, no default route). That is a single-node setup where the router stands in for
the upstream gateway, and changing it is out of scope.

**Migration** `networking_0013`: adds the column and fills it, for routers that have a gateway, with the address they
use today (computed as `_router_external_ip` does). Nothing changes in OVN on upgrade. Existing routers keep sharing the
address until their gateway is cleared and set again; the release notes say so, with the commands.

## Tests

- Two routers on one external network get two different addresses, on their gateway ports and their SNAT rows.
- Clearing a gateway gives the address back; the next router or floating IP can take it.
- Floating IPs, router gateways, VPN gateways and BGP speakers never get an address another one holds.
- A router made before (no `external_ip`) keeps the computed address everywhere, until clear and set gives it its own.
- QoS on a router and the BGP agent config use the router's own address; `external_gateway_info` shows it.
- The migration fills existing gateways and leaves routers without one NULL.

## Lab test

After the unit tests: two routers on the external network, each with a server without a floating IP; both reach the
upstream gateway at the same time (SNAT each through its own address). Then clear and set the gateway of an existing
router and check it moves to an address of its own. Also the SNAT and segment fixes of this branch.

## Left to the builder

Helper names, where the allocator's skip list is built, test file layout.
