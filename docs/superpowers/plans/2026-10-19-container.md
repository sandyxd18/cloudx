# Container Service Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Zun-like single containers on compute nodes, with a tenant OVN port per container.

**Architecture:** `container-api` (controller, 8018) stores `ct_containers`; `container-worker` on each compute node polls the API and reconciles with Docker, plumbing an OVS internal port into the container netns. Same pattern as `file_store` / `lb_worker`.

**Tech Stack:** FastAPI, SQLAlchemy, Docker CLI via `shared.proc.run`, OVS/OVN, networking-api.

**Spec:** `docs/superpowers/specs/2026-10-19-container-design.md`

## Global Constraints

- Ports: API 8018. Config keys `container_api_url`, `container_host` (worker node name). Units `cloudx-container-api`, `cloudx-container-worker` (`KillMode=process`).
- No `--privileged`, host mounts, host network/PID. Always `--network none`, `--cap-drop ALL`, `--security-opt no-new-privileges`, `--pids-limit 256`, mandatory CPU and memory limits.
- Regexes use `\Z`. Services use `shared.proc.run`. Every broad `except Exception` needs `# best-effort: <reason>`. Model/migration drift is tested.
- Do NOT commit, push, tag or release. No git state changes other than `diff/status/log`.
- Docker must not touch iptables or NAT (`/etc/docker/daemon.json`: `iptables:false`, `bridge:none`).

## Review Focus

- Image strings with shell metacharacters, spaces, uppercase repo, or leading `-` (flag injection): rejected 422.
- Env names/values with newlines or `=` in the name: rejected.
- Container restarted by Docker or the worker: the netns PID changes, port is re-plumbed.
- Worker offline: create returns 503, existing containers stay listed.
- Delete from `error` or `creating` state must still clean the OVN port.

---

### Task 1: Validation and plan (pure)

**Files:** Create `services/shared/ct_validate.py`, `services/container_worker/app/plan.py`; Test `tests/container/test_ct_pure.py`

**Interfaces:**
- Produces: `check_image(s: str) -> str`, `check_env(env: dict) -> dict[str,str]`, `check_limits(cpu: float, memory_mb: int) -> tuple[float,int]` (all raise `ValueError`); `plan(want: dict[str,dict], have: dict[str,str]) -> list[tuple]` returning `("create",id)`, `("start",id)`, `("stop",id)`, `("delete",id)`. `have` maps id to docker state (`running`/`exited`).

- [ ] **Step 1: Write failing tests.** `check_image("nginx:1.27")` ok, `"ghcr.io/a/b:tag"` ok, `"nginx; rm"`, `"-v"`, `"Nginx"`, `"a b"`, `""` raise. env: `{"A_1":"x"}` ok; `{"1A":"x"}`, `{"A=B":"x"}`, value with `\n` raise; max 50 vars. limits: cpu 0.1..4, memory 64..4096, else raise. plan: want `running` + not in have -> `create`; want `running` + have `exited` -> `start`; want `stopped` + have `running` -> `stop`; want `deleting` -> `delete` (even absent); equal -> `[]`.
- [ ] **Step 2: Run, expect import failure.**
- [ ] **Step 3: Implement** per the signatures. Image regex `\A[a-z0-9][a-z0-9._/-]{0,127}(:[A-Za-z0-9._-]{1,128})?\Z`.
- [ ] **Step 4: Run, expect pass.**

### Task 2: Models, migration, registry, API

**Files:** Create `services/container/app/main.py`, `services/container/migrations/versions/container_0001_initial_schema.py`, `etc/systemd/cloudx-container-api.service`; Modify `services/migrations/registry.py`; Test `tests/container/test_container_api.py`

**Interfaces:**
- Consumes: Task 1 validators; pattern from `services/file_store/app/main.py` (`_net`, `_get`, `_list`, `_pid`, `InternalAuth`).
- Produces: table `ct_containers` (id, name, project_id, image, command JSON, env JSON, cpu, memory_mb, network_id, subnet_id, port_id, port_name, ip, mac, prefix, gateway, dns, host, status, want ("running"|"stopped"|"deleting"), logs TEXT, error TEXT, created_at; unique project_id+name). Table `ct_hosts` (host PK, seen_at). Endpoints from the spec. `GET /internal/ct-agent/{host}` returns `{"containers":[{id,image,command,env,cpu,memory_mb,port_name,mac,ip,prefix,gateway,dns,want}]}` and upserts the heartbeat; `POST /internal/ct-agent/{host}/report` takes `{"containers":{id:{"state":"running|stopped|error|deleted","error":str|None,"logs":str|None}}}`.

- [ ] **Step 1: Failing API tests** (fake `_net` as in file store): create returns 201 with ip and `creating`; no live host -> 503; duplicate name -> 409; bad image -> 422; two live hosts picks fewer containers; stop/start set `want`; report `running` sets status and logs; `/logs` returns stored text; delete -> 202 `deleting`, report `deleted` removes row and calls `DELETE /ports/<id>`; delete from `error` works; other project sees 404.
- [ ] **Step 2: Run, expect import failure.**
- [ ] **Step 3: Implement** API, migration (idempotent `have` check like `file_store_0001`), registry entry `"container": ("container-api", ["DATABASE_URL"], "cloudx", "services.container.app.main")`, unit file (port 8018). Logs capped at 16 KB on store. Port payload `{"name": f"ct-{id}", "network": network_id, "device_owner": "cloudx:container", "security_group_ids": [...]}`; dns from subnet `dns_nameservers`.
- [ ] **Step 4: Run `tests/container tests/shared/test_migrations.py`, expect pass.**

### Task 3: container-worker

**Files:** Create `services/container_worker/app/main.py`, `etc/systemd/cloudx-container-worker.service`

**Interfaces:**
- Consumes: Task 1 `plan`, Task 2 agent endpoints.

- [ ] **Step 1: Implement** poll loop (5 s) like `file_store_worker`: `docker ps -a --filter name=ct- --format '{{.Names}} {{.State}}'` -> `have`; create = `docker create --name ct-<id> --network none --cpus --memory --pids-limit 256 --cap-drop ALL --security-opt no-new-privileges --dns-less` with env via `-e K=V` list args and `--` before image/command; `start`, then plumb: `docker inspect -f {{.State.Pid}}`, `ip netns attach ct<id8> <pid>` (replace stale), `ovs-vsctl --may-exist add-port br-int ct<id8> -- set Interface type=internal external_ids:iface-id=<port_name>`, move into netns, set MAC, IP/prefix, up, default route. Re-plumb every tick when running and the netns PID changed. Resolv.conf file mounted read-only. Delete = `docker rm -f`, del-port, `ip netns del`. Report state, error and `docker logs --tail 200` (cut to 16 KB) for running containers; only report on change except logs (every tick). Unit: root, `KillMode=process`.
- [ ] **Step 2: Unit-test only the pure parts** (already in Task 1); worker behavior is proven in the lab (Task 6).

### Task 4: CLI

**Files:** Create `cli/cloudx_cli/commands/container.py`, `tests/cli/test_container.py`; Modify `cli/cloudx_cli/common.py` (`"container"` URL, 8018), `cli/cloudx_cli/main.py`.

- [ ] **Step 1: Failing test** (pattern `tests/cli/test_file_store.py`): `container create web --image nginx --network n1 --cpu 0.5 --memory 128 --env A=1 --command sleep --command 10`; `start|stop|restart|delete|logs|list|show`.
- [ ] **Step 2: Implement**, then run `tests/cli`.

### Task 5: Dashboard

**Files:** Create `services/dashboard/frontend/src/pages/Containers.jsx`; Modify `api.js`, `App.jsx`, `components/Layout.jsx`, `services/dashboard/app/main.py` (proxy `/api/container` -> `CONTAINER_API_URL`, default `http://container-api:8018`).

- [ ] **Step 1: Implement** table (name, image, ip, status, host), create modal, start/stop/restart/delete, logs modal; follow `FileStore.jsx`. Run `npm.cmd test` and `npm.cmd run build`, then `git checkout -- package-lock.json` only if it changed... NO: do not use git checkout; if `package-lock.json` changed, report it to the controller instead.

### Task 6: Installer, config, deploy, lab proof

**Files:** Modify `scripts/install-systemd.sh` (add `container-api` to SERVICES; on nodes where `container_host` is set install `docker.io` and write `/etc/docker/daemon.json`), `etc/cloudx/cloudx.conf.sample`.

- [ ] **Step 1:** Deploy (`scripts/deploy-lab.ps1`), run `cloudx-db-migrate container`, enable API on controller, worker on compute and storage nodes (per-service conf `container_api_url`, `container_host`).
- [ ] **Step 2: Prove in the lab:** (1) nginx container gets a tenant IP, reachable from a VM; (2) blocked by a security group; (3) restart keeps IP; (4) logs endpoint shows output; (5) docker did not touch iptables/NAT (compare `iptables -t nat -S` before and after); (6) delete leaves no container, netns, OVS port or OVN port.

### Task 7: Docs, release notes, full suite

**Files:** Create `docs/container.md` (Indonesian), `docs/releases/unreleased-container.md` (English, no version number: the maintainer assigns it, upgrade steps, limitations from the spec).

- [ ] **Step 1:** Write docs. **Step 2:** Run full suite and ruff (commands in the repo notes); expect all pass. **Step 3:** Stop and ask the controller before any commit.
