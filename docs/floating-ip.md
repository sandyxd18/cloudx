# Floating IP

Floating IP follows the CloudX model: the VM keeps its private fixed IP, and OVN creates a NAT mapping between a provider-network IP and that private IP.

Normal workflow:

```bash
networking network show public-net
networking router create router1
networking router add-interface router1 --subnet private-subnet
networking router set-gateway router1 public-net

networking floating-ip create public-net
networking floating-ip associate 192.168.56.100 --server vm1 --router router1
networking floating-ip disassociate 192.168.56.100
networking floating-ip delete 192.168.56.100
```

You can associate by port instead of server:

```bash
networking floating-ip associate 192.168.56.100 --port <port-id> --router router1
```

Association creates an OVN logical router NAT rule:

```text
type=dnat_and_snat external_ip=<floating-ip> logical_ip=<vm-private-ip>
```

## Which port and which router

- **Port:** one the caller can see. `server` is a server's id or its exact name in the caller's own project; another project's server
  or port answers 404. An admin who names a server that exists in several projects gets 409 and uses the id.
- **Router:** the one with an interface on the port's subnet and its gateway on the floating IP's external network. `router` may be
  left out; a router named by hand has to be such a router (409 otherwise), because the NAT row does nothing on another one. On a
  shared network the router of the network's owner serves the port. No such router: 409.
- Associating a floating IP that is in use moves it: the NAT row on the old router goes first.
- `POST /floating-ips` needs `external_network`, also with an address of your choice in `floating_ip`. With `fixed_port` it is
  associated at once, by the same rules.
- A public load balancer follows the same rules: on a network that no router connects to its floating network it shows `ERROR`.

Releases before 2026-12 checked none of this. networking-api names what they left in its journal when it starts and changes nothing:
`floating IP ... is on port ... of another project` (disassociate it unless an admin placed it there on purpose) and `floating IP ...
goes through router ..., which does not serve its port` (associate it again).

In a single-node lab, the floating IP is usually reachable only from the host or the host-only/provider network. Example:

```text
Laptop host -> 192.168.56.100 -> OVN NAT -> 10.10.0.5
```

The floating IP is not configured inside the VM.

## Router gateway address

`router set-gateway` gives the router an address of its own from the external network's allocation pool, the pool
floating IPs come from; floating IPs, router gateways, VPN gateways and BGP speakers never get an address another one
holds. `GET /routers/<id>` shows it in `external_gateway_info.external_fixed_ips`, and the router's SNAT traffic leaves
with it. `router clear-gateway` gives it back. Setting the gateway again on the same network keeps the address.
Allocations on one external network are serialized, so requests at the same time never get the same address. A
floating IP asked for by address (`floating_ip` in `POST /floating-ips`) must be an address of the external network
(400 otherwise) that nothing holds (409 otherwise).

Releases before 2026-12 left a subnet's SNAT row on the router when an interface was removed or the gateway cleared.
networking-api removes such rows when it starts (`removed orphan snat row ...` in its journal); only routers make SNAT
rows, so a row no interface of the router accounts for is one of those.

Routers whose gateway was set before database migration `networking_0013` share one address, just below the pool
(`.99` for a pool starting at `.100`), and keep it on upgrade. Two such routers on one external network answer for the
same address, so the SNAT replies of one can reach the other. Move each of them to an address of its own when its
floating IPs can be detached for a moment (`clear-gateway` refuses while floating IPs use the router):

```bash
cloudx router clear-gateway router1
cloudx router set-gateway router1 public-net
```

An external network without an allocation pool keeps the old behaviour: the router takes the upstream gateway address.
