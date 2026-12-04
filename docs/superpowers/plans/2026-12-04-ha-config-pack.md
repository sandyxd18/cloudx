# HA Configuration Pack Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** `cloudx-manage ha render` writes the HA data-tier and entry-point configuration of three controllers from one inventory.

**Architecture:** one module, `services/shared/ha_render.py`: load and validate, render to `{relative path: (text, mode)}`, write.
`manage.py` only routes. No process is run anywhere.

**Tech Stack:** Python 3.12 stdlib (`tomllib`, `ipaddress`), pytest.

**Spec:** `docs/superpowers/specs/2026-12-04-ha-config-pack-design.md`

## Global Constraints

- No SSH, no subprocess, no write outside the output directory.
- Exactly three controllers, IPv4 only, unknown inventory keys are errors.
- Passwords only from the secrets file; files holding them mode 0600, output directory 0700.
- API ports and frontends must equal `packaging/manifest.toml`.

## Review Focus

- A typo in an inventory key must stop the render, not be ignored (Task 1).
- A name or interface with a newline or space must not reach a config file (Task 1).
- A password with quotes, `#` or `: ` must survive the YAML (Task 2).
- A second render into a used directory must not leave stale files mixed in silently (Task 4: refused without `--force`).
- A separate cluster network must be used for etcd, Patroni, RabbitMQ and raft, and the management one for clients (Tasks 2, 3).

---

### Task 1: Inventory and secrets

**Files:** Create `services/shared/ha_render.py`, `tests/shared/test_ha_render.py`.

**Interfaces (produces):** `Controller(name, address, cluster_address, cluster_host)`, `Inventory(vip, prefix, interface, router_id, clients, apis, controllers)`,
`load_inventory(path: Path) -> Inventory`, `load_secrets(path: Path) -> dict[str, str]`, constants `APIS: dict[str, tuple[str, int, int, str]]`
(unit -> dir, port, workers, frontend) and `DEFAULT_APIS: tuple[str, ...]`. Errors are `ValueError` naming the key.

- [ ] Tests: defaults for `cluster_address`/`cluster_host`/`apis`; refusals (two controllers, unknown key, duplicate address, VIP equal to
  a node, bad address, name with a space, unknown API, missing or empty password); `APIS` equals the manifest.
- [ ] Run `pytest tests/shared/test_ha_render.py`, expect failure; implement; expect pass; commit.

### Task 2: Data tier

**Interfaces (produces):** `render(inv: Inventory, secrets: dict) -> dict[str, tuple[str, int]]`, keys like `ctl01/etc/default/etcd`.

- [ ] Tests: `etc/default/etcd`, `etc/patroni/config.yml` (0600, parsed with yaml), `etc/rabbitmq/{rabbitmq-env.conf,rabbitmq.conf,advanced.config}`,
  `etc/default/ovn-central` (only nodes 2 and 3 carry `--db-*-cluster-remote-addr`), `etc/sysctl.d/{60-nonlocal-bind,90-cloudx-keepalive}.conf`,
  with and without a separate cluster network.
- [ ] Red, implement, green, commit.

### Task 3: Entry point

- [ ] Tests: `etc/haproxy/haproxy.cfg` (acl order: controllers, clients, VIP), `etc/haproxy/conf.d/api.cfg`, `etc/default/haproxy`,
  `etc/keepalived/keepalived.conf` (150/100/90, peers exclude self), its restart drop-in, `etc/cloudx/tls/listen/<unit>.inc` for nginx
  units only, drop-ins for direct units, `usr/local/sbin/cloudx-bind-direct` (0755, compiles), `hosts.snippet`.
- [ ] Red, implement, green, commit.

### Task 4: Write and command

**Interfaces (produces):** `write(files: dict, out: Path, force: bool = False) -> list[Path]`; `cloudx-manage ha render`.

- [ ] Tests: modes on disk, refusal of a non-empty directory, `README.txt` names every file of a node with its install command,
  `manage.main([...])` end to end, a bad inventory exits with the message.
- [ ] Red, implement, green, commit.

### Task 5: Docs

- [ ] Tutorial section 3 uses the command; `docs/production-readiness.md` and `docs/feature-comparison.md` rows; commit.

### Task 6: Lab comparison (read-only)

- [ ] Render with the 8-node lab inventory and dummy secrets; compare each file with ctl01-03 (comments and blank lines stripped,
  password lines redacted). Expected: no difference except ones listed and explained in the PR.
