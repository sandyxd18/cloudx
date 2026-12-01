# Networking QoS

A port can be limited in bandwidth and have its traffic marked with a DSCP value. The limits are enforced by OVN (rows of the
`QoS` table on the port's logical switch), so nothing runs on the compute nodes and the limit follows the VM on a live
migration.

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

## In OVN

For each port and direction one row, priority 1000, tagged `external_ids:cloudx_port=<port id>`:

```
ovn-nbctl qos-list <network>
  from-lport  1000 (inport == "<port>")  rate=400 burst=7 dscp=46
    to-lport  1000 (outport == "<port>") rate=500
ovn-nbctl find QoS external_ids:cloudx_port=<port id>
```

Rows are removed when the port is deleted. networking-api puts back the rows of every port that has a limit or a policy when it
starts (a failure is logged and does not stop the service), so rows lost with a rebuilt OVN database come back with the next
restart.

## Known limits

- If OVN fails halfway through replacing the rows of one port, that port can be left without its rows while the API still shows
  the old values; the next start of networking-api, or any change to the port, puts them back.
- Bandwidth limits and the CloudX dashboard: the QoS policies page lists and edits the rules, and a port's page attaches a policy.

## CLI

```
cloudx qos-policy create gold --shared
cloudx qos-policy bandwidth-rule-add gold --max-kbps 10000 --direction ingress
cloudx qos-policy bandwidth-rule-add gold --max-kbps 5000                  # egress is the default
cloudx qos-policy dscp-rule-add gold --dscp-mark 46
cloudx port set-qos-policy PORT gold
cloudx port clear-qos-policy PORT
cloudx qos-policy list | show gold | bandwidth-rule-delete gold RULE | dscp-rule-delete gold RULE | delete gold
```

