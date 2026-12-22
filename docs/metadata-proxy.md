# Metadata Proxy

Guests reach `169.254.169.254` in one of two ways, chosen by `metadata_mode` in networking-api:

- `localport` (the default since 1.0.25): a metadata port on every network, answered by `cloudx-metadata-agent` on the
  compute node the guest runs on. See [Metadata on every compute node](#metadata-on-every-compute-node-metadata_mode--localport).
- `router` (set `metadata_mode = router`): through the guest's router to `metadata-proxy` on one host, described first
  below. It serves the guests of one host only.

`metadata-proxy` receives VM requests for metadata paths and forwards them to `metadata-api`. The proxy runs on the host network on port `8776` so the VM's source IP can be used for lookup.

Environment:

```env
METADATA_API_URL=http://metadata-api:8775
NETWORKING_API_URL=http://networking-api:8001
METADATA_PROXY_PORT=8776
```

Proxy lookup:

1. Take the request's source IP or `X-Forwarded-For`.
2. Ask networking-api (`GET /internal/ports/by-address?ip=`) for the ports that may have sent from it, in any network:
   the ports holding the address, and the ports with an allowed address pair covering it when it lies in a subnet of
   their own network.
3. Forward to metadata-api with `X-Forwarded-For` and `X-Port-ID` (those port ids, comma separated).
4. metadata-api asks compute by those ports only. compute answers when exactly one live server has one of them, as its
   first port or as a port added with `cloudx server port add`; a port of no server does not count.

The server is never taken from a port's `device_id`: a user can set that field when creating a port. When networking-api
cannot be reached, the proxy forwards without ports and compute looks the server up by address (one live server with
that address, else `404`).

When upgrading from a release that named the server by `device_id`, upgrade `cloudx-compute-api`, `cloudx-metadata-api`
and `cloudx-networking-api` together. In between, a request may be answered `404` (never with another VM's data) and
the guest can read the config drive.

In `router` mode, to set up the metadata host route:

```bash
sudo scripts/setup-metadata-route.sh --dry-run
sudo scripts/setup-metadata-route.sh --force
```

To clean up the metadata rule:

```bash
sudo scripts/cleanup-metadata-route.sh --dry-run
sudo scripts/cleanup-metadata-route.sh --force
```

The rule only targets `169.254.169.254:80` to the metadata-proxy port. This serves one host; the default `localport`
mode below does not need the rule.

## What a request goes through (`router` mode)

A VM sends its request to `169.254.169.254` through its router. The router needs a route for that address whose next hop is the host that runs `metadata-proxy`, with an address on the provider network (`INTERNAL_VIP_ADDRESS` of networking-api makes it add the route when an interface is added to a router; otherwise add `169.254.169.254/32` with that next hop to the router's `routes`). On that host the `iptables` rule above sends the request to the proxy, and the host needs a route back to the VM's subnet through the router (`setup-metadata-route.sh` adds it). Only VMs whose traffic leaves through the node of that host are served.

The proxy finds the VM by the source address, so the router must not translate it. networking-api therefore adds the address set `cloudx_metadata` (`169.254.169.254`) to the OVN NAT database and lists it as `exempted_ext_ips` on every NAT row of every router: the subnet `snat` rows and the `dnat_and_snat` row of a floating IP. It does this when a row is made and again each time networking-api starts, so routers and floating IPs from before the change are covered after an upgrade. Before this, the proxy saw the router's external address (or the floating IP) and answered `404` to every VM. To check a router, `ovn-nbctl list nat` shows `exempted_ext_ips` with the address set's UUID on each row.

## Overlapping address ranges

In router mode the proxy knows a VM only by its source address. If two live instances (for example in two projects) hold the same address, or one holds it and another may send with it through an allowed address pair in its own subnet, the address does not say which VM is asking, so `compute` answers `404`. Those VMs read their SSH keys and user-data from the config drive. In `localport` mode (below) the network is known, so only ports of the same network count.

## Metadata on every compute node (`metadata_mode = localport`)

The router path above serves one host and needs a router, host routes and NAT exemptions; on a cloud with more than
one compute node guests time out and are configured from the config drive only. With `metadata_mode = localport` each
guest is answered on the node it runs on, with or without a router, and overlapping address ranges work. It was opt-in
in 1.0.24 and is the default since 1.0.25: a networking-api with no `metadata_mode`, or an empty one, runs in this mode.

How it works:

- networking-api gives every IPv4 subnet that has DHCP a metadata port, also the segment-bound subnets of a routed
  network: an OVN `localport` named `meta-<subnet id>` (`device_owner` `network:distributed`) with an address of that
  subnet. Ports made before metadata ports were per subnet are named `meta-<network id>` and go on serving their
  subnet. A metadata port shows in the port list, does not count against the port quota,
  cannot be deleted on its own and goes with its subnet. The subnet's DHCP row gets option 121
  (`classless_static_route`) with `169.254.169.254/32` through that address and the default route through the
  gateway; a client that gets option 121 ignores option 3, so the default route is in it too.
- `cloudx-metadata-agent` (in the `cloudx-metadata-proxy` package, started with `cloudx-metadata-proxy`) runs on every
  compute node. Every 5 seconds (`metadata_agent_interval`) it reads which logical ports are bound on the node (the
  `iface-id` of the interfaces on `br-int`), asks networking-api for the metadata ports of their networks, and for each
  keeps a namespace `cxmeta-<id>` with one veth on `br-int` per metadata port of the network (the port's MAC and
  address inside, `external_ids:cloudx-metadata` naming the namespace on the OVS side), and `169.254.169.254` on its
  `lo`. It answers `169.254.169.254:80` there and names the ports of the namespace's network that may have sent from
  the source address (holding it, or covering it with an allowed address pair); compute names the server, as above. The namespace has no route out, so a guest cannot reach the node through it.
- Routers get no `169.254.169.254` route in this mode, and `setup-metadata-route.sh` is not needed.

**Upgrading a cloud that ran `router` mode.** Upgrade `cloudx-metadata-proxy` (1.0.24 or newer, which has the agent)
on every compute node first and check that `cloudx-metadata-agent` is running there (the agent serves whatever metadata
ports exist; until networking-api is upgraded too, it logs a 404 every pass and changes nothing). Then upgrade the
controllers. When `cloudx-networking-api` restarts without a `metadata_mode` line it switches to this mode: it gives
every existing network its metadata port and route. Each IPv4 subnet with DHCP takes one address for its port (the
first free one); a subnet with no free address gets none, networking-api logs a warning for that network and goes on
with the others. Routers made in `router` mode keep their `169.254.169.254` route; it does no harm. To keep the
`router` mode instead, set in `/etc/cloudx/networking-api/networking-api.conf` on every controller, before the upgrade:

```ini
[DEFAULT]
metadata_mode = router
```

Guests pick the route up when they renew their DHCP lease (at most `lease_time`, one hour, later; `sudo dhcpcd -n eth0` on CirrOS,
`sudo networkctl renew eth0` or a reboot elsewhere). To check a node: `ip netns list` shows a `cxmeta-` namespace per
network with a guest there, and `journalctl -u cloudx-metadata-agent` logs each one it sets up or removes.

To switch back, set `metadata_mode = router` and restart networking-api on every controller: at start it removes the
DHCP route again; the metadata ports stay until their subnet is deleted. A guest can keep the route until it gets a
fresh lease (a renewal does not always drop a static route); that does no harm, since the metadata port stays and the
agents keep serving it. Routers made while localport was on have no
metadata route; set and clear their interfaces again, or add the route by hand, if the router path is wanted.

Limits in this release:

- External networks get no metadata port, and an IPv4 subnet without DHCP has no route to give (config drive only).
- No IPv6 metadata (`fe80::a9fe:a9fe`).
- A guest whose port has port security off can send with another address of its network, and so be taken for that VM,
  as with any metadata service that names a VM by its address. With `anti_spoofing = enforce` (docs/anti-spoofing.md; not the
  default in the 1.0 line) every other guest port can only send from its own addresses; with `audit` or `off` it can too.