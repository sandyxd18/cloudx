# Routed networks in containers, file shares and load balancers

Date: 2026-12-05/06 (overnight run). Status: implemented on branch feat/routed-network-services. Decisions are Claude's,
under the overnight rules Sandy set on 2026-12-05.

## Why

Routed networks (#186) bind each subnet to a segment that only some nodes reach. compute-api places servers on a node
that reaches the segments of their ports. Container, file store and load balancer APIs also make ports, and ignored this:
on a routed network their `POST /ports` without a subnet got networking-api's 400, which they turned into a 502; with a
subnet they could put the workload on a node that does not reach that segment, where it has no network.

## Approaches

1. **Each service asks networking-api which nodes reach the segment and names the node on the port** (chosen). The same
   `GET /internal/segment-hosts` compute-api uses, plus a `subnet` parameter; `host` on `POST /ports` (allowed for service
   calls since #186) makes networking pick the subnet of that node's segment, or refuse.
2. Let the services read the OVN southbound database: duplicates networking's logic, and these services have no OVN access.
3. Only pass networking's refusals through and leave placement as is: the user would have to know which segment each
   container node reaches, which only an admin can learn.

## Design

- networking-api: `segment-hosts` takes `subnet` too (the nodes that reach that subnet's segment).
- `shared/segments.py`: `reaching(candidates, hosts)` filters node names by short name; `hosts` None keeps all.
- **Container**: the network is looked up as the caller (names are per project), then the node is picked among live nodes
  that reach (of the named subnet's segment, if any); none: 409 before anything is made; no answer from networking: 503.
  The port is created with `host`.
- **File store**: one node (`FILE_STORE_HOST`), so no choice to make: the port is created with `host`, and networking's
  409 (node reaches no segment, or a subnet of another segment) is passed on.
- **ALB**: the node is picked first (it decided nothing about the VIP before), the VIP port is made with `host`. Failover
  asks `segment-hosts?port=<vip port>` and moves the ALB only to a node of that segment; when networking does not answer,
  that ALB's failover waits for the next pass, because a move could break the VIP.
- **NLB**: no node; networking's 400 (name a subnet) is passed on.
- All three services pass networking's 400 and 409 through as they already passed 404, instead of a 502.
- `host` is only read by networking for routed networks, so sending it on plain networks changes nothing.

## Not done

NLB traffic across segments (OVN LB with clients or members on another segment) is not tested or designed. Moving a
container or a file store node is not part of these services. The dashboard has no field for these cases.

## Tests

Unit tests run against the real networking app (`tests/networking_peer.py`, now with `make_routed`): container placement
and addresses per segment, named subnet, no node, plain network, networking without an answer; file store address per
node, refusals; ALB placement and VIP, named subnet, no node, failover limited to the segment; NLB needs a subnet.

Lab: the lab runs none of these three services, and building segments would change host networking, which the
overnight rules exclude. The networking-api part (`segment-hosts?subnet=`) is checked on the lab.
