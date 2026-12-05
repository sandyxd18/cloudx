# Segment-Bound Subnets Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A subnet can be bound to a flat or VLAN network segment; servers get an address of the segment their node reaches and are only placed or moved where that stays true.

**Architecture:** networking-api owns the binding, reads which chassis reach which segment from the OVN southbound database, picks the subnet of a port from its `host`, and answers `GET /internal/segment-hosts`. compute-api turns that answer into a scheduler filter for every operation that chooses a node.

**Tech Stack:** FastAPI, SQLAlchemy, Alembic, Click, pytest.

**Spec:** `docs/superpowers/specs/2026-12-04-segment-subnet-binding-design.md`

## Global Constraints

- IPv4 only; one subnet per segment; a network's subnets are all bound or all unbound; no binding after creation.
- Segments of a routed network that make a localnet port (flat, vlan) use different physical networks.
- Nodes match chassis by short host name (`name.split(".")[0]`).
- Networking unreachable or southbound unreadable for a routed network: 503. A 404 from an older networking-api: no restriction.
- `segment_id` on a subnet is shown to an admin only.
- Tests: `~/.cache/cloudx-test-venv/bin/python -m pytest ... -q -p no:warnings`. `git add` files by name only.

## Review Focus

- A server with two NICs, one on a routed and one on a plain network: only the routed one restricts the node.
- A network that is not routed behaves exactly as before, including port creation without `host` and with the southbound database down.
- A node that maps two segments' physical networks of one network is never chosen.
- A failed server create on a routed network leaves no port, volume or placement claim behind.
- Deleting the bound subnet, then the segment, then the network works in that order.

---

### Task 1: networking-api, binding rules

**Files:** Modify `services/networking/app/{models.py,schemas.py,serializers.py,routers/subnets.py,routers/segments.py,routers/l3.py}`; create `services/networking/app/routed.py`, `services/networking/migrations/versions/networking_0011_subnet_segment.py`; test `tests/networking/test_routed_networks.py`.

**Interfaces — Produces:** `Subnet.segment_id: str | None`; `SubnetIn.segment_id: str | None`; `routed.bound_subnets(db, network_id) -> list[Subnet]`; `routed.check_subnet(db, network, segment_id: str | None, ip_version: int, current) -> None`; `routed.check_new_segment(db, network, network_type, physical_network) -> None`.

- [ ] **Step 1: failing tests**: bind two vlan segments on `rack1`/`rack2` (201, `segment_id` in the reply and in `GET /subnets/{name}` for an admin, `null` for a member of the owning project); refusals with status: member 403, unknown segment or segment of another network 404, geneve 400, external network 400, IPv6 bound or IPv6 beside bound 400, unbound beside bound 409, bound beside unbound 409, second subnet on a segment 409, segment sharing a physical network with another segment of the network 409 (on binding and on `POST /segments`); `DELETE /segments/{id}` with a bound subnet 409 and 200 after the subnet is deleted; router interface on a bound subnet 409.
- [ ] **Step 2:** run `pytest tests/networking/test_routed_networks.py`; expected: FAIL (`segment_id` ignored).
- [ ] **Step 3:** implement; `check_subnet` runs before any OVN DHCP row is created; migration adds nullable `segment_id` with index `ix_networking_subnets_segment_id` to `networking_subnets`, down_revision `networking_0010`.
- [ ] **Step 4:** run `pytest tests/networking`; expected: PASS.
- [ ] **Step 5:** commit `feat(networking): bind a subnet to a network segment`.

### Task 2: networking-api, reach, ports and the host answer

**Files:** Modify `services/networking/app/{routed.py,schemas.py,routers/ports.py,routers/segments.py}`; test `tests/networking/test_routed_networks.py`.

**Interfaces — Consumes:** Task 1. **Produces:** `routed.reach(db, network_id) -> dict[str, Subnet]` (short chassis host name → subnet; 503 when `ovn_cli._chassis_table()` is empty); `PortIn.host: str | None`; `GET /internal/segment-hosts?network=ID&port=ID` (repeatable, internal auth) → `{"hosts": null | [str]}`.

- [ ] **Step 1: failing tests** with `ovn_cli._chassis_table` patched to chassis `comp01.lab` (`rack1:br1`), `comp02` (`rack2:br2`), `comp03` (`rack1:br1,rack2:br2`): port with `host=comp01` gets a 10.1.0.x address and `comp02` a 10.2.0.x one; no `host` and no subnet 400; no `host`, subnet named 201; host and named subnet disagree 409; `comp03` and an unknown host 409; empty chassis table 503; plain network with an empty chassis table still creates ports, with or without `host`. Endpoint: plain network `{"hosts": null}`; routed `["comp01", "comp02"]`; a segment with no free address drops its hosts; a port gives its segment's hosts; routed plus plain network gives the routed answer; two restrictions intersect; empty chassis table 503; unknown ids are ignored.
- [ ] **Step 2:** run; expected: FAIL (404 on the endpoint, wrong subnet).
- [ ] **Step 3:** implement. A host counts only when exactly one flat/vlan segment of the network is on a physical network it maps, and that segment is bound; two or more is logged. "Free address" is `allocate_fixed_ip` not raising 409 (it writes nothing).
- [ ] **Step 4:** run `pytest tests/networking`; expected: PASS.
- [ ] **Step 5:** commit `feat(networking): pick a port's subnet from its host and say which hosts reach a segment`.

### Task 3: compute-api

**Files:** Modify `services/compute/app/{service.py,routers/servers.py,routers/ops.py,routers/server_actions.py}`; test `tests/compute/test_routed_scheduling.py`.

**Interfaces — Consumes:** the endpoint and `PortIn.host` of Task 2. **Produces:** `service.segment_hosts(network_ids=(), port_ids=()) -> set[str] | None` (compute host names; None = no restriction); `service.require_reach(reach: set[str] | None, host: str | None) -> None` (409 naming the host and the segments); `claim_host(..., reach=None)`, `fallback_host(..., reach=None)`, `_constraints(..., reach=None)`.

- [ ] **Step 1: failing tests**: `segment_hosts` maps `comp01.lab` to compute host `comp01`; `{"hosts": null}`, a body without `hosts` and a 404 give None; 502/503 give 503. `_constraints` intersects `reach` with the other filters and raises 409 when nothing is left. Server create on two networks asks for both ids before claiming, passes `only_hosts`, and sends `host` with every port; a create refused for no host leaves no port or root volume. `place_and_build` and `live_migration_payload` ask with all of the server's port ids and filter the claim; a named target that does not reach is 409 and the server record is unchanged. Attaching a port the server's host does not reach is 409 and nothing is cast.
- [ ] **Step 2:** run; expected: FAIL (`segment_hosts` does not exist).
- [ ] **Step 3:** implement. In create, fetch every network before `claim_host`.
- [ ] **Step 4:** run `pytest tests/compute`; expected: PASS (strict fakes of `api_get` in existing tests may need to answer the new URL with `{"hosts": None}`).
- [ ] **Step 5:** commit `feat(compute): place and move servers only where their network segments reach`.

### Task 4: CLI and documentation

**Files:** Modify `cli/cloudx_cli/commands/network.py`, `docs/networking-rbac-scopes-segments.md`, `docs/live-migration.md`, `docs/feature-comparison.md`; test `tests/cli/test_subnet_create.py`.

- [ ] **Step 1: failing test**: `subnet create ... --segment SEG` posts `segment_id: SEG`; without it the key is absent.
- [ ] **Step 2:** run; expected: FAIL (no such option).
- [ ] **Step 3:** add `--segment`; document the rules, upgrade order (networking-api and `db migrate` before compute-api), what is not covered, and that it is not lab-tested.
- [ ] **Step 4:** run `pytest tests/cli`, `scripts/check_feature_comparison.py`, and `scripts/check_doc_commands.py` on a clean checkout; expected: all ok.
- [ ] **Step 5:** commit `feat(cli): subnet create --segment, with documentation`.

## Not in this plan

A lab check: it needs two compute nodes with different bridge mappings and a gateway between two VLANs, which the lab does not have.
