# Networking QoS that reaches OVN: design

Status: approved by Sandy's hand-over ("kamu saja yang pilih dan langsung mulai", 2026-12-01). Built in one PR; the other
Networking gaps of `docs/feature-comparison.md` (address scopes, segments, RBAC per network) are separate PRs after it.

## Why

`docs/feature-comparison.md` lists QoS as done (bandwidth-limit policies, per-port `qos_max_kbps` and `qos_burst_kbps`),
but nothing reaches the data path. Lab check, 2026-12-01: a port created with `qos_max_kbps=1000` has no row in the OVN `QoS`
table and no option on its logical switch port. The policies are stored only; `qos.py` says so ("nothing to apply to OVN
here") and no port refers to a policy. A QoS rule type added on top of that would be one more stored value, so the first
step is to make the existing limits real.

## Goals

- The limit of a port is enforced by OVN: `qos_max_kbps` / `qos_burst_kbps` (egress, as before in meaning) and the rules of
  a QoS policy attached to the port.
- A port can refer to a policy (`qos_policy_id`); the rules of the policy apply to it. A change to a rule applies to every
  port that uses the policy.
- One new rule type that OVN can enforce: `dscp_marking`.
- The rows follow the port: removed when the port or the policy is removed, restored when networking-api starts.

## Non-goals

- `minimum_bandwidth` and `packet_rate_limit`: OVN's QoS table has no guaranteed minimum and no packet-rate rate; they are
  not offered, and the feature table says why.
- A policy on a network (applies to all its ports), QoS for floating IPs and routers, dashboard and CLI screens for the
  attachment (the API is the surface here).
- Changing what a port without any QoS does (no rows, no cost).

## Approaches

1. **OVN `QoS` rows per port and direction (chosen).** One row per port and direction in the logical switch's `qos_rules`,
   match `inport == "<lsp>"` (from-lport, the VM's egress) or `outport == "<lsp>"` (to-lport, its ingress), `bandwidth:rate`
   and `bandwidth:burst`, and `action:dscp` on the egress row. Rows carry `external_ids:cloudx_port=<port id>` so they can be
   found, replaced and cleaned without parsing the match. Enforced by OVS meters on the chassis of the port, no host tooling.
2. `ovs-vsctl set interface ingress_policing_rate` on the tap by compute-worker. Only one direction, only on the node of the
   VM, lost on a live migration, and the networking service would have to talk to compute nodes. Rejected.
3. `tc` on the tap by compute-worker. Same drawbacks, plus a per-node agent. Rejected.

## Design

- **Effective rules of a port** (pure function, `app/qos_ovn.py`): start with the legacy egress limit when `qos_max_kbps` is
  set; a policy then overrides by (type, direction). Several bandwidth rules for the same direction in one policy (the API
  allowed that): the lowest `max_kbps` wins. DSCP: the egress row also carries `action:dscp=<value>`; a policy has at most
  one `dscp_marking` rule (the API answers 409 for a second one).
- **OVN rows**: priority 1000. `apply_port_qos(db, port)` removes the port's rows (found by `external_ids:cloudx_port`), then
  creates the wanted ones with `create QoS ... -- add Logical_Switch <ls> qos_rules @q`. `clear_port_qos(port)` only removes.
  Idempotent; a port with no rules gets no rows.
- **Hooks**: port create (when it has a limit or a policy), port update (limit or policy changed), port delete, the
  rule routes of a policy (add or delete a rule re-applies to its ports), policy delete (409 while a port uses it), and
  networking-api start (`bootstrap_port_qos`, every port that has QoS, so rows lost with the OVN database come back; a failure is
  logged, never fatal).
- **API**: `PortIn` / `PortUpdate` take `qos_policy_id` (id or name, visible to the caller; `null` detaches); ports show
  `qos_policy_id`; new `POST /qos/policies/{id}/dscp_marking_rules` and `DELETE .../dscp_marking_rules/{rule}`; policies show
  rules of both types (`type: bandwidth_limit | dscp_marking`).
- **Data**: `networking_ports.qos_policy_id` (nullable), table `networking_qos_dscp_rules` (id, qos_policy_id cascade, dscp_mark,
  created_at), migration `networking_0008`, idempotent like the others. DSCP values are the ones Neutron accepts
  (0, 8, 10, 12, 14, 16, 18, 20, 22, 24, 26, 28, 30, 32, 34, 36, 38, 40, 46, 48, 56).

## Review focus

- A direction with two bandwidth rules must not produce two rows that fight.
- Deleting a port or a policy must not leave rows in OVN.
- A port on a network with no OVN switch yet or an OVN error must fail the request the way other OVN calls do (502), and the
  stored value must not claim a limit that is not applied.
- Starting with an unreachable OVN must not stop networking-api.

## Lab check

Create two guests on one network, limit one port, measure a transfer with and without the limit; look at the `QoS` rows and
the OVS meters; delete the port and see the rows go.
