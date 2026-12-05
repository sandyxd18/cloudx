# Networking QoS

A port, a network, a floating IP or a router can be limited in bandwidth and have its traffic marked with a DSCP value. The
limits are enforced by OVN (rows of the `QoS` table on a logical switch), so nothing runs on the compute nodes and the limit
follows the VM on a live migration.

## Rules

| Rule | Endpoint | Direction | Notes |
|---|---|---|---|
| Bandwidth limit | `POST /qos/policies/{id}/bandwidth_limit_rules` `{max_kbps, max_burst_kbps, direction}` | `egress` (what the VM sends) or `ingress` (what it receives) | `max_kbps` > 0; burst 0 = no burst allowance |
| DSCP marking | `POST /qos/policies/{id}/dscp_marking_rules` `{dscp_mark}` | egress | One per policy (a second answers 409); values 0, 8, 10, 12, 14, 16, 18, 20, 22, 24, 26, 28, 30, 32, 34, 36, 38, 40, 46, 48, 56 |

Minimum bandwidth and packet-rate limits are not offered: OVN has no guaranteed minimum and no packets-per-second rate.

## Attaching to a port

```
POST  /ports        {"name": "p1", "network": "net", "qos_policy_id": "<id or name>"}
PATCH /ports/p1     {"qos_policy_id": null}                              # detach
PATCH /ports/p1     {"qos_max_kbps": 5000, "qos_burst_kbps": 500}        # the older per-port limit, egress
```

(`PUT` works like `PATCH`.)

- The policy must be visible to the caller (own project, `shared`, or admin); otherwise 404.
- `qos_max_kbps` stays an egress limit. A bandwidth rule of the policy for the same direction replaces it; a rule for the
  other direction is added to it.
- Two bandwidth rules for one direction in the same policy: the lowest `max_kbps` is applied.
- A change to a rule (add or delete) is applied to every port that uses the policy. A policy used by a port cannot be deleted
  (409); detach it first.
- A request that OVN refuses (502) stores nothing new.

## Attaching to a network, a floating IP or a router

```
PATCH /networks/net            {"qos_policy_id": "<id or name>"}     # null detaches
PATCH /floating-ips/203.0.113.10  {"qos_policy_id": "<id or name>"}
PATCH /routers/r1              {"qos_policy_id": "<id or name>"}
```

(`PUT` works like `PATCH`; the field is also returned by `GET`.) The policy must be visible to the caller, as for a port.

- **Network:** the policy is the default of every port of the network. A port with a policy of its own keeps that one (the
  policies are not added together), and the per-port limit `qos_max_kbps` still applies as it does for a port policy. Ports of
  the network service (`device_owner` starting with `network:`, such as DHCP) are left out. A port created later takes the
  policy at once; changing the policy or one of its rules changes the ports that use it.
- **Floating IP:** limits the traffic of the floating address. The rows exist while the address is associated: they are made
  when it is associated (or when the policy is set on an associated address) and removed when it is disassociated or released.
  The policy stays stored while the address is free.
- **Router:** limits the traffic of the router's gateway address, the address the SNAT of every instance without a floating IP
  leaves from. All those instances share the one limit, and traffic that goes out through a floating IP is not part of it. The
  rows exist once the router has a gateway, and are removed when the router is deleted.
- Egress and ingress mean the same as for a port: what leaves through the address, and what arrives at it.
- A policy used by a network, a floating IP or a router cannot be deleted (409), like one used by a port.

## In OVN

For each port and direction one row, priority 1000, tagged `external_ids:cloudx_port=<port id>`:

```
ovn-nbctl qos-list <network>
  from-lport  1000 (inport == "<port>")  rate=400 burst=7 dscp=46
    to-lport  1000 (outport == "<port>") rate=500
ovn-nbctl find QoS external_ids:cloudx_port=<port id>
```

A floating IP and a router put their rows on the logical switch of the external network, where their traffic passes the router's
gateway port `lsp-<router>-external` (`<router>` is the router's `ovn_name`), tagged `external_ids:cloudx_fip=<id>` / `cloudx_router=<id>`:

```
  from-lport  1000 (inport == "lsp-r1-external" && ip4.src == 203.0.113.10)   rate=800
    to-lport  1000 (outport == "lsp-r1-external" && ip4.dst == 203.0.113.10)  rate=500
```

For a router the address is the gateway address. Rows are removed when the port, the floating IP or the router is deleted.
networking-api puts back the rows of every port that has a limit or a policy (its own or its network's), and of every floating
IP and router that has a policy, when it starts (a failure is logged and does not stop the service), so rows lost with a
rebuilt OVN database come back with the next restart.

## Known limits

- If OVN fails halfway through replacing the rows of one port, that port can be left without its rows while the API still shows
  the old values; the next start of networking-api, or any change to the port, puts them back.
- The rows of a floating IP or a router limit the traffic where it passes the gateway port, so the chassis that hosts the gateway
  meters it. A router limit covers the gateway address only: the traffic of the instances that have a floating IP is limited by
  the policy of that floating IP, not by the router's.
- Measured in the lab (OVN 24.03): a limit of 800 kbps egress / 500 kbps ingress on a floating IP made 600 KB take 5.6 s out and
  9.3 s in (about 880 and 530 kbps), against 0.1 s without the policy; the same 800 kbps on the router took 5.6 s for an
  instance that has no floating IP. OVN meters drop the packets above the rate, so a TCP transfer settles close to the limit.
- IPv4 only for floating IPs and routers (the gateway address and floating IPs are IPv4 here).
- Clearing the gateway of a router removes its rows; the policy stays on the router and its rows come back with the next gateway.
- The rules of a policy can be addressed by the policy's id or name (`/qos/policies/gold/bandwidth_limit_rules`).
- The dashboard: the QoS policies page lists and edits the rules; the pages of a port, a network, a router and the floating IPs
  list attach a policy.

## CLI

```
cloudx qos-policy create gold --shared
cloudx qos-policy bandwidth-rule-add gold --max-kbps 10000 --direction ingress
cloudx qos-policy bandwidth-rule-add gold --max-kbps 5000                  # egress is the default
cloudx qos-policy dscp-rule-add gold --dscp-mark 46
cloudx port set-qos-policy PORT gold
cloudx port clear-qos-policy PORT
cloudx network set-qos-policy NETWORK gold | clear-qos-policy NETWORK
cloudx router set-qos-policy ROUTER gold | clear-qos-policy ROUTER
cloudx floating-ip set-qos-policy 203.0.113.10 gold | clear-qos-policy 203.0.113.10
cloudx qos-policy list | show gold | bandwidth-rule-delete gold RULE | dscp-rule-delete gold RULE | delete gold
```

