# Anti-spoofing of server ports

A guest can only send packets that use its own MAC address and its own IP addresses. OVN drops anything else at the port, on
the compute node, before it reaches the network. Before this setting existed, a guest that sent with the address of another
server (or with a gateway's address) was taken for that server by the security group rules and by the metadata agent.

What is allowed from a port, with `anti_spoofing = enforce`:

- its MAC address and its fixed IPs (IPv4 and IPv6);
- every address of its **allowed address pairs** (the pair's own MAC when it has one, else the port's);
- DHCP and ARP/ND at start-up (source `0.0.0.0`, `::`, link-local `fe80::/64`).

Ports that belong to the network itself are never restricted: routers, VPN and BGP ports, localnet and the metadata
`localport`, and any port whose `device_owner` starts with `network:`. A port with **port security off**
(`networking port security-disable`) is not restricted either.

## The setting

`anti_spoofing` in `/etc/cloudx/cloudx.conf` (read by `networking-api`; restart it after a change):

| Value | What happens |
|---|---|
| `enforce` | packets that do not match are dropped (OVN `port_security`) |
| `audit` | nothing is dropped; the packets `enforce` would drop are logged, see below |
| `off` | nothing is done, and what a previous mode set is removed |

In the 1.0 release line the default is `off`: without a line in the conf nothing changes, on a new install and on an upgrade.
Version 2.0 audits upgraded clouds and enforces on new installs. To protect a 1.0 cloud, follow "Moving a cloud to enforce" below.

After a restart (and then every five minutes) `networking-api` brings every port to the mode: it sets or clears
`port_security` where it differs, creates or removes the audit rules, and does nothing else. A change of mode therefore needs
no work per port. A port is also brought to the mode when it is created, changed, or has its port security turned on or off.

## Moving a cloud to enforce

1. Write `anti_spoofing = audit` in `/etc/cloudx/cloudx.conf` and restart `networking-api` on every controller.
2. Let the cloud run through a normal week, including what runs rarely (failovers, backups, scheduled jobs).
3. On **each compute node** run `sudo cloudx-manage networking spoof-audit`. It reads `/var/log/ovn/ovn-controller.log`
   (`--file` names another file, `--json` prints JSON) and counts, per port, the source MAC and address that `enforce` would drop:

   ```
   PORT                                  MAC                ADDRESS        PACKETS
   1bcf4b75-6194-4b68-bde1-41b50c742dbb  02:63:20:e2:97:73  10.253.10.200  19
   ```

   Run it on the node that hosts the guest; the log of another node does not hold its packets. The OVN log rotates, so a
   long window needs the rotated files too (`--file` takes one file at a time).
4. For each line that is a legitimate use, add the address to the port's allowed address pairs:
   `PATCH /ports/{id}` with `{"allowed_address_pairs": [{"ip_address": "10.253.10.200"}]}` (a pair with a `mac_address` allows
   that MAC as well; the list replaces the old one). The CLI has no command for it yet.
5. Set `anti_spoofing = enforce` and restart `networking-api`. From then on the guests that were listed in step 3 and given
   a pair keep working; one you missed loses that traffic (it shows as a guest that cannot reach, or be reached at, that address).
   Put the setting back to `audit` to find it.

Things that need a pair, because the guest sends with an address that is not its own:

- a virtual IP that moves between servers (keepalived/VRRP, Pacemaker);
- MetalLB in layer 2 mode and other tools that answer ARP for a service address;
- macvlan/ipvlan and containers that are bridged onto the guest's network with their own MAC and IP;
- a nested hypervisor whose VMs are bridged, or a router, firewall or VPN appliance that forwards other networks' packets
  (use port security off for these instead: they send with any source);
- IP-in-IP or other tunnels that keep the inner source (overlay networks such as Flannel/VXLAN or Calico IP-in-IP send with the
  node's own address and need nothing).

Load balancer VIPs of the cloud's own load balancer, floating IPs and SNAT are done by OVN at the router, not by the guest, and
need nothing.

## How it is done

- `enforce`: `ovn-nbctl lsp-set-port-security PORT <entries>`, with exactly the entries of the port's `addresses` (the OVN rows
  that also make it answer ARP/ND for those addresses). OVN turns them into flows in the `ls_in_check_port_sec` and
  `ls_in_apply_port_sec` stages of the logical switch.
- `audit`: one port group per port, `pg_spoof_<port id without dashes>`, holding one `from-lport` ACL at priority 3000 with
  action `allow` and logging (`name=spoof_<port id>`, severity `info`). The match is the negation of what `enforce` lets
  through. Security groups here only drop on the `to-lport` side (the `from-lport` rules are allows), so the audit ACL
  weakens nothing.
- Anything made by these modes is named `pg_spoof_*`; `networking-api` removes the groups of ports that are gone and all of them
  when the mode is `enforce` or `off`.

## Limits

- A packet dropped by `enforce` leaves no trace in the cloud's logs. To see what would be dropped before turning it on, use
  `audit`.
- `spoof-audit` reads one node's log. For the whole cloud run it on every compute node (for example with `ssh`).
