# Metadata Proxy

`metadata-proxy` receives VM requests for metadata paths and forwards them to `metadata-api`. The proxy runs on the host network on port `8776` so the VM's source IP can be used for lookup.

Environment:

```env
METADATA_API_URL=http://metadata-api:8775
NETWORKING_API_URL=http://networking-api:8001
METADATA_PROXY_PORT=8776
```

Proxy lookup:

1. Take the request's source IP or `X-Forwarded-For`.
2. Query `networking-api /ports`.
3. Match `fixed_ip` or `ip_address`.
4. Forward to metadata-api with `X-Forwarded-For`, `X-Networking-Port-ID`, and `X-Instance-ID`.

To set up the metadata host route:

```bash
sudo scripts/setup-metadata-route.sh --dry-run
sudo scripts/setup-metadata-route.sh --force
```

To clean up the metadata rule:

```bash
sudo scripts/cleanup-metadata-route.sh --dry-run
sudo scripts/cleanup-metadata-route.sh --force
```

The rule only targets `169.254.169.254:80` to the metadata-proxy port. This is still single-node lab behaviour, not the full CloudX metadata agent.

## What a request goes through

A VM sends its request to `169.254.169.254` through its router. The router needs a route for that address whose next hop is the host that runs `metadata-proxy`, with an address on the provider network (`INTERNAL_VIP_ADDRESS` of networking-api makes it add the route when an interface is added to a router; otherwise add `169.254.169.254/32` with that next hop to the router's `routes`). On that host the `iptables` rule above sends the request to the proxy, and the host needs a route back to the VM's subnet through the router (`setup-metadata-route.sh` adds it). Only VMs whose traffic leaves through the node of that host are served.

The proxy finds the VM by the source address, so the router must not translate it. networking-api therefore adds the address set `cloudx_metadata` (`169.254.169.254`) to the OVN NAT database and lists it as `exempted_ext_ips` on every NAT row of every router: the subnet `snat` rows and the `dnat_and_snat` row of a floating IP. It does this when a row is made and again each time networking-api starts, so routers and floating IPs from before the change are covered after an upgrade. Before this, the proxy saw the router's external address (or the floating IP) and answered `404` to every VM. To check a router, `ovn-nbctl list nat` shows `exempted_ext_ips` with the address set's UUID on each row.

## Overlapping address ranges

The proxy identifies a VM by its source address. If two live instances (for example in two projects) hold the same address, the address does not say which VM is asking, so the proxy answers `404` and does not forward the request; `compute` answers `404` to a lookup by address in the same case. Those VMs read their SSH keys and user-data from the config drive.

## Metadata on every compute node (`metadata_mode = localport`)

The router path above serves one host and needs a router, host routes and NAT exemptions; on a cloud with more than
one compute node guests time out and are configured from the config drive only. With `metadata_mode = localport` each
guest is answered on the node it runs on, with or without a router, and overlapping address ranges work. It is off by
default in this release.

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
  `lo`. It answers `169.254.169.254:80` there and finds the VM by the namespace's network and
  the source address. The namespace has no route out, so a guest cannot reach the node through it.
- Routers get no `169.254.169.254` route in this mode, and `setup-metadata-route.sh` is not needed.

To switch it on, upgrade `cloudx-metadata-proxy` on every compute node first (the agent serves whatever metadata ports
exist; until networking-api is upgraded too, the agent logs a 404 from it every pass and changes nothing), then on
every controller set in `/etc/cloudx/networking-api/networking-api.conf`:

```ini
[DEFAULT]
metadata_mode = localport
```

and restart `cloudx-networking-api`. At start it gives every existing network its metadata port and route. Guests pick
the route up when they renew their DHCP lease (at most `lease_time`, one hour, later; `sudo dhcpcd -n eth0` on CirrOS,
`sudo networkctl renew eth0` or a reboot elsewhere). To check a node: `ip netns list` shows a `cxmeta-` namespace per
network with a guest there, and `journalctl -u cloudx-metadata-agent` logs each one it sets up or removes.

To switch back, set `metadata_mode = router` (or remove the line) and restart networking-api: at start it removes the
DHCP route again; the metadata ports stay until their subnet is deleted. A guest can keep the route until it gets a
fresh lease (a renewal does not always drop a static route); that does no harm, since the metadata port stays and the
agents keep serving it. Routers made while localport was on have no
metadata route; set and clear their interfaces again, or add the route by hand, if the router path is wanted.

Limits in this release:

- External networks get no metadata port, and an IPv4 subnet without DHCP has no route to give (config drive only).
- No IPv6 metadata (`fe80::a9fe:a9fe`).
- A port added to a running server (`cloudx server port add`) carries no `device_id`, so a request the guest sends
  from that interface is answered 404 (in both modes); the guest gets its metadata through its first port.
- A guest whose port has port security off can send with another address of its network, and so be taken for that VM,
  as with any metadata service that names a VM by its address.
