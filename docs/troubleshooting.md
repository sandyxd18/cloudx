# Troubleshooting

## `/dev/kvm` Missing

Enable nested virtualization in the outer hypervisor and verify:

```bash
ls -l /dev/kvm
grep -E '(vmx|svm)' /proc/cpuinfo
```

## Libvirt Socket

```bash
virsh -c qemu:///system list --all
sudo journalctl -u cloudx-compute-worker -n 100 --no-pager
compute host check
```

If the socket is missing, restart libvirt:

```bash
sudo systemctl enable --now libvirtd
```

If `virsh` fails with `Failed to connect socket to '/var/run/libvirt/libvirt-sock': Permission denied`, add your user to the host libvirt groups, then log out and log back in:

```bash
sudo usermod -aG libvirt,kvm "$USER"
newgrp libvirt
virsh -c qemu:///system list --all
```

As a temporary check, run the console command shown by `compute server console vm1 --json` with `sudo virsh`.

## OVS/OVN Binding

```bash
ovs-vsctl br-exists br-int
ovs-vsctl show
networking ovn show
```

Each VM tap should have `external_ids:iface-id`, `attached-mac`, `vm-id`, and `iface-status=active`.

If create fails with `Cannot find device "tap-mini-..."`, restart the worker after updating the packages:

```bash
sudo systemctl restart cloudx-compute-worker cloudx-compute-api
compute host check
```

`compute host check` should report `tun_available: true`; `/dev/net/tun` must exist on the compute node and the worker must run on the host (the `cloudx-compute-worker` unit does).

If create fails with `"dev" not a valid ifname`, the worker is still running code with the old 17-character tap name format. Restart `cloudx-compute-worker` after updating; valid Linux interface names are limited to 15 characters, and current tap names use the form `tap-mini-xxxxxx`.

If create fails with `The tap-mini-... interface already exists`, restart `cloudx-compute-worker` after updating the code. The domain XML must set `managed="no"` on the pre-created tap device so libvirt reuses it instead of trying to create it again:

```bash
sudo systemctl restart cloudx-compute-worker cloudx-compute-api
compute server delete vm1
```

## Server Goes ERROR

Inspect:

```bash
compute server show vm1
sudo journalctl -u cloudx-compute-api -u cloudx-compute-worker -n 200 --no-pager
virsh -c qemu:///system list --all
```

If the error says `Cannot access storage file ... seed.iso: No such file or directory`, make sure the host directories exist and restart the services:

```bash
sudo scripts/prepare-host-libvirt.sh --create-br-int
sudo systemctl restart cloudx-compute-worker cloudx-compute-api cloudx-block-store-api
```

The paths under `/var/lib/cloudx/compute/instances`, `/var/lib/cloudx/compute/cache`, and `/var/lib/cloudx/volumes` must exist on the node that runs the worker.

If the error says `Timed out waiting for volume ... to become available`, the root volume was still being created when `root_volume_wait_timeout` (3600 s by default) ran out. `cloudx volume list` shows it as `creating`. Importing a large image into a slow Ceph cluster is the usual cause (a 600 MB Ubuntu image took about 17 minutes on the lab); if the volume is `available` now, create the server again with `--boot-volume` (API) instead of importing the image again, and raise `root_volume_wait_timeout` in `/etc/cloudx/compute-worker/compute-worker.conf`. A volume that stays `creating` for good means block-store-worker is not answering: look at `journalctl -u cloudx-block-store-worker` on the controllers and storage nodes.

Then clean leftovers:

```bash
sudo scripts/cleanup-all.sh --dry-run
sudo scripts/cleanup-all.sh --force
```

## Metadata

Host debug path:

```bash
compute server show vm1
curl "http://localhost:8775/openstack/latest/meta_data.json?instance_id=<server-id>"
```

### VM cannot reach `http://169.254.169.254`

In the default `localport` mode (`metadata-proxy.md`) a guest reaches metadata through the metadata port of its subnet,
answered by `cloudx-metadata-agent` on its own compute node. Check, in this order:

- the guest has the route: `ip route` shows `169.254.169.254` via an address of its subnet. A guest that booted before
  the switch gets it at its next DHCP renewal (`sudo dhcpcd -n eth0` on CirrOS, `sudo networkctl renew eth0` or a
  reboot elsewhere). A subnet without DHCP, an IPv6-only subnet or an external network has no route to give;
- the subnet has its port: `cloudx port list` shows a `meta-<subnet id>` port (`network:distributed`). If not, the
  networking-api log names the network (a subnet with no free address gets none);
- the agent runs on the guest's node: `systemctl status cloudx-metadata-agent`, `ip netns list` shows a `cxmeta-`
  namespace for the network, `journalctl -u cloudx-metadata-agent` logs each one it sets up;
- networking-api is not set to `metadata_mode = router`.

With `metadata_mode = router` the path is a host-level setup: `metadata-proxy` listens on port 8776 of the host, and `scripts/setup-metadata-route.sh` adds an `iptables` redirect for `169.254.169.254:80` on that host plus host routes back to the VM subnets through the OVN router's external address (`metadata-proxy.md`). It therefore works for VMs on a single host that does both, and a VM on any other compute node times out (`wget: download timed out`).

This does not stop VMs from booting. SSH keys and user-data are delivered through the config drive (NoCloud), and CirrOS reads them from there; the metadata endpoint is only needed by images that cannot read a config drive. Use the config drive or the host debug URL above when validating metadata content.

## Floating IP

Floating IP requires an external network and a router gateway:

```bash
networking network show public-net
networking router set-gateway router1 public-net
```

`no router connects the port's subnet to the floating IP's external network` (409): the router needs an interface on the server's
subnet (`router add-interface`) and its gateway on the network the floating IP comes from. See
[floating-ip.md](floating-ip.md#which-port-and-which-router).

Host bridge preparation is explicit and dry-run by default:

```bash
sudo scripts/bootstrap-provider-network.sh --dry-run
```

### Floating IP does not answer ARP (router gateway on the wrong chassis)

The router's external port is pinned to one OVN gateway chassis. That chassis must have `ovn-cms-options=enable-chassis-as-gw`
and an `ovn-bridge-mappings` entry for the provider network (`physnet1:br-ex`), which on a multi-node install means the
infra nodes and not the compute nodes. Check where a router's gateway is and which chassis can carry it (`<router>` is
the router's `ovn_name` from `GET /routers/<id>`, see [ovn.md](ovn.md#names-in-ovn)):

```bash
sudo ovn-nbctl lrp-get-gateway-chassis lrp-<router>-external
sudo ovn-sbctl --columns=name,hostname,other_config list chassis | grep -E 'hostname|ovn-cms-options|ovn-bridge-mappings'
sudo ovn-sbctl --bare --columns=chassis find port_binding logical_port=cr-lrp-<router>-external
```

If the gateway names a compute node, or a chassis name that no longer exists in `ovn-sbctl list chassis`, move it
(the higher priority wins; remove the wrong entry afterwards):

```bash
sudo ovn-nbctl lrp-set-gateway-chassis lrp-<router>-external <chassis-name> 20
sudo ovn-nbctl lrp-del-gateway-chassis lrp-<router>-external <wrong-chassis-name>
```

Routers created by an older build were pinned to the first chassis in the Southbound DB; recreate them or move the gateway as above.

### Chassis renamed after Open vSwitch restarted

`ovs-ctl` rewrites `external_ids:system-id` from `/etc/openvswitch/system-id.conf` every time Open vSwitch starts. Older
`cloudx-setup-compute` runs set the node name only with `ovs-vsctl`, so a restart (an unattended upgrade is enough) turned the
chassis name into a random UUID and left gateway entries pointing at a chassis that no longer exists. Check each node:

```bash
cat /etc/openvswitch/system-id.conf
sudo ovs-vsctl get open_vswitch . external_ids:system-id
```

If the two differ, the next Open vSwitch restart will rename the chassis. Make the intended name permanent first; when the value
in the database already is the node name this changes nothing that is running:

```bash
echo <node-name> | sudo tee /etc/openvswitch/system-id.conf
```

If the chassis was already renamed, either keep the new name (the two values agree, nothing more to do except repointing
gateways as above) or go back to the node name: write it to both places, restart `ovn-controller`, and delete the stale row
on a node with OVN central (`sudo ovn-sbctl chassis-del <old-name>`). Restarting `ovn-controller` on a node with running VMs
can interrupt their network for a moment; use a maintenance window.

### Provider network overlaps the Docker bridge

Docker's default bridge `docker0` takes `172.17.0.1/16`, even while it is down with no containers. If the provider network uses
`172.17.0.0/16` (or contains it), on every host with Docker:

- the host treats `172.17.0.1` as its own address, so pinging the upstream gateway from that host reaches the host itself;
- the connected route `172.17.0.0/16 dev docker0` (shown as `linkdown`) is found before a route through `br-ex`, so `ssh <floating-ip>` from the host fails with `No route to host` while `ping -I br-ex` works.

Pick a provider CIDR outside `172.17.0.0/16`. If you must keep it, move Docker's bridge in `/etc/docker/daemon.json`
(`{"bip": "10.200.0.1/24"}`, or `{"bridge": "none"}` as the container service already requires) and restart Docker. As a
workaround on one host, ping with `ping -I br-ex <ip>` and add a more specific route: `sudo ip route add <ip>/32 dev br-ex`.

A second Docker effect shows up on a host that NATs the provider network (for example a Proxmox node with a `vmbr` bridge
as the provider bridge and another as the uplink). Docker sets the `FORWARD` policy to `DROP` and accepts only traffic from
`docker0`, so traffic that the host routes between the provider bridge and the uplink is dropped even when the CIDR does not
overlap: `router set-gateway` succeeds and the router's external port answers ARP, but instances have no outbound access.
`iptables -L FORWARD -v -n` shows the drop counter rising while you ping from an instance. Allow the forwarding in
`DOCKER-USER`, which Docker never overwrites. Example for `vmbr2` as the provider bridge, `vmbr0` as the uplink and
`172.20.0.0/16` as the network that may reach floating IPs, written in the bridge stanza with `-C ... || -I ...` so
`ifreload` does not stack duplicates:

```
post-up iptables -N DOCKER-USER 2>/dev/null || true
post-up iptables -C DOCKER-USER -i vmbr2 -o vmbr0 -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER -i vmbr2 -o vmbr0 -j ACCEPT
post-up iptables -C DOCKER-USER -i vmbr0 -o vmbr2 -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER -i vmbr0 -o vmbr2 -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT
post-up iptables -C DOCKER-USER -i vmbr0 -o vmbr2 -s 172.20.0.0/16 -m conntrack --ctstate NEW -j ACCEPT 2>/dev/null || iptables -I DOCKER-USER -i vmbr0 -o vmbr2 -s 172.20.0.0/16 -m conntrack --ctstate NEW -j ACCEPT
```

If you change the provider CIDR to get out of the overlap (the lab uses `172.22.0.0/16` with the host at `172.22.0.1`), change
the bridge address and the `MASQUERADE` source in the same stanza, and update `provider_cidr`, `provider_gateway`,
`provider_allocation_start` and `provider_allocation_end` in `/etc/cloudx/networking-api/networking-api.conf` on every node
that has the file. The `public-net` and `public-subnet` rows keep the old values and there is no API to edit an external
subnet: when no router, port or floating IP uses the network, update `networking_networks` and `networking_subnets` in one SQL
transaction, otherwise delete and recreate `public-net`; then restart `cloudx-networking-api`. Each router's own external
address comes from the allocation pool, like a floating IP; it is `external_gateway_info.external_fixed_ips` in
`GET /routers/<id>`. `provider_gateway` is only the next hop. Routers whose gateway was set before database migration
`networking_0013` all share the address just below the pool (`.99` for a pool starting at `.100`), see
[floating-ip.md](floating-ip.md#router-gateway-address).

### VM has no outbound access (floating IP or router SNAT)

First find where the packet stops. `ovn-trace` shows the logical path; capture on the **physical uplink** of the gateway chassis, not
on `br-ex`: the internal `br-ex` port only sees traffic addressed to the host itself.

```bash
# on the VM: ping a public address; on the gateway chassis (see "Floating IP does not answer ARP" to find it):
sudo tcpdump -nn -e -i <PROVIDER_IF> 'icmp or arp'
```

- Requests leave with the floating IP (or the router's external address) as source and the upstream gateway's MAC as destination, but no reply comes back: CloudX and OVN are fine and the problem is upstream. The provider range must be routed or NATed by the gateway, and the uplink must accept frames from the router's own MAC address. On a virtualization host (Proxmox, VMware, libvirt) the virtual NIC's MAC or anti-spoofing filter can drop frames whose source MAC is not the NIC's own; disable that filter on the provider NIC. The Proxmox cause is the usual suspect but has not been confirmed on the lab, where only the missing replies were observed.
- No ARP for the gateway at all: check `ovn-nbctl lr-route-list <router>` (default route via the provider gateway) and that the gateway chassis has the `physnet1:br-ex` mapping.
- Requests never reach the uplink: use `ovn-trace` on the VM's logical switch to see where the packet is dropped (security group egress ACLs, a missing router port).

### A name lookup from a VM takes 5 seconds or more

`ping <ip>` answers at once but `ping example.com` waits. A subnet created without nameservers hands the VM `dns_upstream` from `cloudx.conf` (`1.1.1.1,8.8.8.8` in the sample). The VM asks the first server, waits 5 seconds and only then asks the second, so one unreachable server delays every first lookup. Some networks drop UDP port 53 to some public resolvers. To see which one, query each from the compute node:

```bash
python3 - <<'EOF'
import socket, struct
msg = struct.pack(">HHHHHH", 1, 0x0100, 1, 0, 0, 0) + b"\x06github\x03com\x00" + struct.pack(">HH", 1, 1)
for server in ("1.1.1.1", "8.8.8.8"):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(3)
    try:
        s.sendto(msg, (server, 53)); s.recvfrom(512); print(server, "answers")
    except OSError:
        print(server, "no reply")
EOF
```

Put the servers that answer first, or only those, in `dns_upstream` in `/etc/cloudx/cloudx.conf`, then `sudo systemctl restart cloudx-networking-api`. Subnets that already exist keep the nameservers they were created with; create new ones, or pass `--dns-nameserver` to `cloudx subnet create`. Seen on the quickstart test machine, where `1.1.1.1`, `1.0.0.1` and `9.9.9.9` got no reply from the lab network and `8.8.8.8` answered in 20 ms. CirrOS's `nslookup` does not show this reliably; use `ping <name>` and time it.

### Gateway IP collides with the real LAN gateway (bridged provider network)

If the provider network's `PROVIDER_INTERFACE` is a **bridged** adapter onto a physical LAN
(not an isolated host-only network), `networking-api` used to derive the OVN router's
external gateway IP as `network_address + 1` of `INTERNAL_VIP_ADDRESS`. On a `/24` LAN this
is almost always `.1` — which is already the real router's address. Symptoms:

- ARP for the floating IP intermittently resolves to the physical router's MAC instead of
  the OVN router port's MAC.
- Instances boot but hang retrying `169.254.169.254` metadata forever (`failed N/20`).
- `ping <floating-ip>` from the host times out even though NAT/ACL flows show hits.

Fix: set explicit provider network keys in `/etc/cloudx/networking-api/networking-api.conf` (read by
`networking-api`) to an address range that does **not** overlap anything else on the physical LAN:

```ini
[DEFAULT]
provider_cidr = 192.168.18.0/24
provider_gateway = 192.168.18.90        # any free host on the LAN, NOT the real gateway
provider_allocation_start = 192.168.18.200
provider_allocation_end = 192.168.18.220
```

Then `sudo systemctl restart cloudx-networking-api` and recreate `public-net`/`public-subnet`/
`router1` from scratch — the gateway IP is baked into the network row at creation time and is
not corrected retroactively. After `router set-gateway`, if `get_local_chassis_id()` logged a
warning (e.g. ovn-controller had just restarted), the external port stays unbound — confirm
with `ovn-sbctl list Port_Binding cr-lrp-<router>-external` (`chassis` must be non-empty,
`up: true`) and fix manually if needed:

```bash
CHASSIS=$(ovn-sbctl --format=list --columns=name find Chassis | grep -oP '(?<=: ")[^"]+')
ovn-nbctl lrp-set-gateway-chassis lrp-<router>-external "$CHASSIS"
```

Also add the host route for the private subnet via the **OVN gateway IP**, not the real LAN
gateway:

```bash
sudo ip route add 192.168.12.0/24 via 192.168.18.90 dev br-ex
```

## Volume Attach

If attach fails with `Bus 'pci.0' does not support hotplugging`, update and restart `compute-worker`, then recreate the VM. New domains include a `virtio-scsi` controller and block-store volumes attach as SCSI disks for hotplug support:

```bash
sudo systemctl restart cloudx-compute-worker cloudx-compute-api cloudx-block-store-api
compute server delete vm1
compute server create vm1 --image cirros --flavor tiny --network private-net --key-name mykey
block-store volume attach vol1 --server vm1
```

If a previous server delete left a volume stuck as `in-use`, repair only the block-store attachment metadata:

```bash
block-store volume force-detach vol1
```

## Installation

### OVN chassis does not register (`already has encap ip ... cannot duplicate`)

`/var/log/ovn/ovn-controller.log` repeats `'<uuid>' already has encap ip '<ip>' and type 'geneve', cannot duplicate on '<node>'`
and `ovn-sbctl show` has no chassis for the node. The `ovn-controller` that `ovn-central` brings had already registered the node
under a random UUID; OVN refuses a second chassis with the same encap IP until the first is gone. `cloudx-setup-compute` deletes
the old row itself. If it could not reach the Southbound DB, do it by hand with the UUID from the log message:

```bash
sudo ovn-sbctl --db=tcp:<controller-ip>:6642 chassis-del <uuid>
```

`ovn-controller` retries every 15 seconds and registers by itself afterwards.

### `HTTP 400: No volume types are configured`

`cloudx server create` fails with "An admin must create at least one volume type before creating volumes". Every server creates a
root volume in block-store, so a volume type and a storage backend are required before the first VM. Set the backend up with
`cloudx-setup-storage` (quickstart step 6) and create the type:

```bash
cloudx volume-type create gp2 --backend lvm --disk-type sata_ssd --max-iops 3000 --max-throughput 125
```
