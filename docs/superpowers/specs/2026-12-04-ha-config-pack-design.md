# HA configuration pack: design

Date: 2026-12-04. Approved by Sandy.

## Intent

The HA tutorial (`docs/tutorials/ha-control-plane.md`) gives the etcd, Patroni, RabbitMQ, OVN raft, HAProxy and keepalived configuration as
snippets with one lab's addresses. The same addresses have to agree across many files (the HAProxy `acl` and `server` lines, the keepalived
peers, `ETCD_INITIAL_CLUSTER`, `pg_hba`). One missed edit breaks HA quietly. Write all of them from one inventory.

## Goals

- `cloudx-manage ha render --inventory ha.toml --secrets secrets.toml --out DIR` writes one folder per controller, mirroring `/`, plus
  `hosts.snippet` and `README.txt` with the copy commands.
- The output equals what the 8-node lab runs today (verified by a read-only comparison).
- The tutorial uses it and keeps its explanations and gates.

## Non-goals and anti-goals

- No orchestration: no SSH, no package install, no service start or restart, no write outside `DIR`.
- Not covered: Ceph (tutorial section 2), `cloudx.conf` and service URL edits (3.4 and 3.5), cluster join commands, TLS.
- Not more or fewer than three controllers (nothing else was tried).

## Approaches

1. Shell and `sed` templates as used in the lab. Simple, but untestable and nothing keeps the files consistent.
2. Static templates under `deploy/ha/` filled by hand. The main problem stays.
3. **Chosen:** a renderer in `cloudx-common` reading one inventory. Testable, consistent; it ships with `cloudx-common`, so that package
   is installed on one node before section 3.

## Inventory

`vip`, `prefix`, `interface`, `router_id`, `clients` (addresses besides the controllers that may reach PostgreSQL and RabbitMQ on the VIP:
compute and storage nodes), optional `apis` (unit names; default the eleven of tutorial section 3.4), and exactly three `[[controller]]`
tables with `name`, `address`, optional `cluster_address` (default `address`) and `cluster_host` (default `name`, or `name-c` when the
cluster address differs). The first controller bootstraps OVN and gets the highest VRRP priority. Unknown keys are errors. IPv4 only.

Secrets: a separate TOML file with `replication_password` and `superuser_password` (Patroni). They never come from the command line.

## Output decisions

- `pg_hba` lists the three controllers' cluster addresses as /32 (what the lab runs; the tutorial's /29 snippet was wider).
- The `acl` stays on `listen postgres` only, as the tutorial's file and the lab have it.
- The keepalived `Restart=on-failure` drop-in is included (the lab runs it; a `kill -9` was not re-tested with it).
- API listeners: nginx-fronted units get a `/health` check and a `tls/listen/<unit>.inc`; direct units (dashboard, metadata-api,
  object-store-api) get the `cloudx-bind-direct` drop-in. The dashboard uses `balance source`.
- The wrapper passes the node certificate to the direct services (`shared.launcher.tls_for`), unlike the old tutorial snippet.
- Files holding passwords are mode 600; `DIR` is mode 700. A non-empty `DIR` is refused without `--force`.
