# Instance HA: fence at the NFS server (phase 2) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When a protected server's node fails, cut that node off the NFS server before the evacuation, so the image lock is released at once and the old guest cannot write to a file the new guest has opened.

**Architecture:** The block-store-worker on the NFS server blocks the node's address with an nftables set and then expires the node's NFSv4 client state. ha-api learns each node's address from the heartbeat, passes it with `POST /internal/fence`, and removes the block on `cloudx ha reset`. Without the settings, nothing changes from phase 1.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy + Alembic (`services/ha/migrations`), RabbitMQ RPC (`shared.rpc`), `nft`, knfsd `/proc/fs/nfsd/clients`, pytest.

**Spec:** `docs/superpowers/specs/2026-11-29-ha-nfs-volumes-design.md`, section "Phase 2, revised proposal". Phase 1 is in main (`docs/ha.md`, "Servers on NFS").

## Global Constraints

- Settings unset or an outside NFS server: the fence answers `no-fence` exactly as in phase 1; `tests/block_store/test_fence_nfs.py` and `tests/ha/test_ha_nfs_api.py` pass unchanged.
- Order inside the worker is fixed: block first, expire second. Never expire a node that is not blocked.
- Fail closed: a fence error means no evacuation (the existing `Failure("fence failed: ...")` path); a `reset` whose unfence fails leaves the host `fenced`.
- Only an IPv4 address that `ipaddress.IPv4Address` accepts reaches `nft`; arguments are passed as a list, never through a shell.
- Schema changes only through an Alembic revision (`services/ha/migrations/versions/ha_0003_address.py`, `down_revision = "ha_0002"`).
- No change to `ha-watchdog`. English in code, comments and docs. Commit trailers as in the repo's recent commits.

## Review Focus

- A node that is alive, writing, and cut off from ha-api only: the block must be in place before `expire`, or the lock of a live writer is released. (Task 2 test: call order.)
- A node with no reported address, or settings missing on one side: the recovery must say the NFS volume was not fenced, not claim success. (Task 3.)
- The NFS server's worker is down: `/internal/fence` answers an error for the NFS volume and the host is not evacuated. (Task 3, 4.)
- `ha reset` when the unfence fails: HTTP 502 and the state stays `fenced`; retry works. (Task 4.)
- Fence twice, or unfence an address that was never blocked, or fence several NFS volumes of one node in one call: idempotent, one worker call per call of the endpoint. (Task 2, 3.)

---

### Task 0: Lab spike (only on instruction; answers the open risk before code)

**Files:** none in the repo; notes go to `cloudx-notes/ha-lab`.

- [ ] **Step 1:** `nfs-lab-setup.sh`; on the NFS server (`ceph01`) confirm `nft --version`, `ls /proc/fs/nfsd/clients/*/info` after a mount, and that `info` shows `address: "IP:port"` (record the exact format).
- [ ] **Step 2:** Guest with a root on NFS and a writer on `comp01`. On `ceph01`: add the address to an nft set dropping tcp 2049, then `echo expire > /proc/fs/nfsd/clients/<id>/ctl`. Expected: the lock is free within seconds (start a second qemu on the file from `comp02` by hand), the old guest's I/O stalls.
- [ ] **Step 3:** Remove the address from the set while the new guest runs and the old qemu is still alive. Record whether the old guest's queued writes reach the file (mtime and content of a counter written by both). Decision rule: **no write seen** → proceed with Tasks 1-5 as written; **a write seen** → stop and bring Sandy the result: `ha reset` would have to wait for the old node's guests to be destroyed, and Task 4 changes.
- [ ] **Step 4:** Measure the evacuation time of a protected NFS server on a powered-off node with the manual fence, to compare with 64-102 s of phase 1. `nfs-lab-teardown.sh`.

### Task 1: The node reports its address

**Files:**
- Modify: `services/compute_worker/app/main.py` (`send_heartbeat`, add `node_address`)
- Modify: `services/ha/app/main.py` (`Host.address`, `heartbeat`, `/hosts` listing)
- Create: `services/ha/migrations/versions/ha_0003_address.py` (add nullable `ha_hosts.address`, model it on `ha_0002_watchdog_at.py`)
- Test: `tests/compute_worker/test_heartbeat_address.py`, `tests/ha/test_ha_api.py`

**Interfaces:**
- Produces: `node_address() -> str | None` in compute_worker main: `COMPUTE_NFS_ADDRESS` if set, else the local address of a UDP socket connected to the ha-api host (no packet sent), else `None`. Heartbeat body gains `"address"` (omitted when `None`).
- Produces: `ha_hosts.address` (`String`, nullable); `GET /hosts` items gain `"address"`.

- [ ] **Step 1: Write the failing tests:** `test_heartbeat_sends_the_configured_address`, `test_heartbeat_has_no_address_key_when_unknown` (compute worker, `requests.post` monkeypatched); `test_heartbeat_stores_the_address_and_keeps_it_when_a_later_beat_has_none`, `test_hosts_listing_shows_the_address` (ha api).
- [ ] **Step 2:** `pytest tests/compute_worker/test_heartbeat_address.py tests/ha/test_ha_api.py -q`; expected: the four fail.
- [ ] **Step 3:** Implement the model column, the revision, the heartbeat handling (`if body.get("address"): h.address = body["address"]`) and `node_address()`.
- [ ] **Step 4:** Same command; expected: pass.
- [ ] **Step 5: Commit** `feat(ha): a node reports its address in the heartbeat`.

### Task 2: The worker fences and unfences an NFS client

**Files:**
- Create: `services/block_store_worker/app/drivers/nfs_fence.py`
- Modify: `services/block_store_worker/app/main.py` (handlers, `HANDLERS` entries, setting `STORAGE_NFS_FENCE`)
- Test: `tests/block_store_worker/test_nfs_fence.py`

**Interfaces:**
- Produces in `nfs_fence.py`: `NFSD_CLIENTS_DIR = Path(os.getenv("NFSD_CLIENTS_DIR", "/proc/fs/nfsd/clients"))`; `valid_address(address: str) -> str` (raises `ValueError`); `block(address: str) -> None` (creates table `inet cloudx_ha_fence`, set `blocked` of `ipv4_addr` and an input chain rule `ip saddr @blocked tcp dport 2049 drop` when missing, then adds the element); `unblock(address: str) -> None` (no error when absent); `expire_clients(address: str) -> int` (writes `expire` to `ctl` of each client dir whose `info` has that address; returns the count); `fence(address: str) -> str` (`"ok"` when a client was expired, `"no-client"` when none matched; the address is blocked in both cases); `unfence(address: str) -> None`.
- Produces in main: `handle_fence_nfs_client(args) -> {"result": str}` and `handle_unfence_nfs_client(args) -> {}`, registered as `fence_nfs_client` and `unfence_nfs_client`; both raise when `STORAGE_NFS_FENCE` is not `true` on this worker.

- [ ] **Step 1: Write the failing tests** with a fake clients directory in `tmp_path` and the `nft` call monkeypatched to a recorder: `test_fence_blocks_before_it_expires` (recorded order), `test_fence_expires_only_the_clients_of_that_address`, `test_fence_answers_no_client_but_still_blocks`, `test_fence_twice_is_harmless`, `test_unfence_of_an_unblocked_address_is_harmless`, `test_an_address_that_is_not_ipv4_is_refused_before_any_command` (`"1.2.3.4; reboot"`, a hostname, `"::1"`), `test_handlers_refuse_when_the_worker_is_not_the_fence_worker`.
- [ ] **Step 2:** `pytest tests/block_store_worker/test_nfs_fence.py -q`; expected: fail (module missing).
- [ ] **Step 3:** Implement `nfs_fence.py` (list-argument `subprocess`, no shell; `info` parsing by the format recorded in Task 0 step 1) and the two handlers.
- [ ] **Step 4:** Same command; expected: pass. Run `ruff check` with the repo's lint command.
- [ ] **Step 5: Commit** `feat(block-store-worker): fence an NFS client by blocking its address and expiring its state`.

### Task 3: block-store routes the fence to the NFS server's worker

**Files:**
- Modify: `services/block_store/app/routers/volumes.py` (`fence`, new `unfence`)
- Test: `tests/block_store/test_fence_nfs.py` (existing cases stay; add the new ones here)

**Interfaces:**
- Consumes: `clients.call_worker(host, method, payload)`; `STORAGE_NFS_FENCE_HOST` read with `os.getenv` at module level.
- Produces: `POST /internal/fence` accepts `node_address`; for an NFS volume, when `STORAGE_NFS_FENCE_HOST` and `node_address` are both set it calls `fence_nfs_client` **once per request** on that host and answers its result (`ok` or `no-client`) for every NFS volume; otherwise `no-fence` as before. `POST /internal/unfence {"address": str}` answers `{"result": "ok"}` after `unfence_nfs_client`, or `{"result": "no-fence"}` when the host setting is empty. Errors answer `error: ...` per volume as the route does today.

- [ ] **Step 1: Write the failing tests:** `test_nfs_volume_is_fenced_on_the_fence_host`, `test_two_nfs_volumes_make_one_worker_call`, `test_no_address_keeps_no_fence`, `test_no_fence_host_keeps_no_fence`, `test_worker_failure_is_reported_for_the_volume`, `test_unfence_calls_the_worker`, `test_unfence_without_a_fence_host_is_no_fence`.
- [ ] **Step 2:** `pytest tests/block_store/test_fence_nfs.py -q`; expected: the new ones fail, the old ones pass.
- [ ] **Step 3:** Implement the branch and the route (the existing Ceph and iSCSI branches untouched).
- [ ] **Step 4:** Same command plus `tests/block_store/test_fence.py tests/block_store/test_fence_ceph.py`; expected: pass.
- [ ] **Step 5: Commit** `feat(block-store): fence an NFS volume's node on the NFS server`.

### Task 4: ha-api fences with the address and unfences on reset

**Files:**
- Modify: `services/ha/app/monitor.py` (`Api.fence`, new `Api.unfence`, `recover` wording), `services/ha/app/main.py` (`reset_host`)
- Test: `tests/ha/test_ha_monitor.py`, `tests/ha/test_ha_nfs_api.py`

**Interfaces:**
- Consumes: `Host.address` (Task 1), `/internal/fence` with `node_address` and `/internal/unfence` (Task 3).
- Produces: `Api.fence(iqn: str, volume_ids: list[str], address: str | None = None) -> dict[str, str]` (sends `node_address` when given; accepts `no-client` next to `ok`, `no-watcher`, `no-fence`); `Api.unfence(address: str) -> str`. `recover` passes `h.address`; the NFS note says `no NFS fence for VOLUME; only the image lock and the watchdog stop an old guest` only for `no-fence`, and nothing extra for `ok` / `no-client`. `reset_host` calls `Api.unfence(h.address)` first when the host has an address and answers 502 without changing the state when that raises.

- [ ] **Step 1: Write the failing tests:** `test_fence_sends_the_node_address`, `test_a_no_client_result_is_not_a_failure`, `test_recover_passes_the_host_address`, `test_the_nfs_note_is_only_for_no_fence`, `test_reset_unfences_the_address`, `test_reset_without_an_address_skips_the_unfence`, `test_reset_whose_unfence_fails_is_502_and_the_host_stays_fenced`, `test_a_fence_error_for_an_nfs_volume_means_no_evacuation`.
- [ ] **Step 2:** `pytest tests/ha -q`; expected: the new ones fail.
- [ ] **Step 3:** Implement. **Step 4:** Same command; expected: all of `tests/ha` pass. **Step 5: Commit** `feat(ha): fence an NFS server's node by address and unfence on reset`.

### Task 5: Lab run and docs (only on instruction)

**Files:**
- Modify: `docs/ha.md` ("Servers on NFS": third guard, settings, the operator step, limits), `docs/storage-backends.md`, `docs/superpowers/specs/2026-11-29-ha-nfs-volumes-design.md` (status)
- Lab: add the new files to `cloudx-notes/ha-lab/tools/patch-node.sh`; `hatest-nfs-both.sh`, `hatest-nfs-poweroff.sh`

- [ ] **Step 1:** Settings on the lab: `STORAGE_NFS_FENCE=true` on `ceph01`'s worker, `STORAGE_NFS_FENCE_HOST` on block-store, nodes' heartbeats carrying the address (check `ha hosts`).
- [ ] **Step 2:** Re-run phase 1's cases: node powered off (evacuation time against 64-102 s), node alive and cut off from ha-api only (lock free at once, old guest frozen), node cut off from ha-api and the NFS server with `ha-watchdog` stopped. For each: the file's content and mtime watched for a second writer.
- [ ] **Step 3:** `ha reset` after each: the node mounts again and its stale guest is destroyed; `ha reset` with the NFS worker stopped answers 502.
- [ ] **Step 4:** Write the results and limits (outside NAS, NFS-server reboot clears the nft table and the grace period lets old clients reclaim locks, every guest of the node is cut off) into `docs/ha.md`; `tests/docs` still only shows the known failure.
- [ ] **Step 5: Commit** `docs(ha): fence at the NFS server, lab results`.

## Self-review

Spec coverage: the mechanism, order, settings, fail-closed, reset, address source and the open risk each have a task (0-4); docs and lab in 5. Types: `address` is `str | None` from the heartbeat to `Api.fence`; the worker's `fence(address) -> "ok" | "no-client"` matches the block-store result list and `Api.fence`'s accepted set. Not in this plan: an outside NAS, persistence of the nft table across an NFS-server reboot, `ha-watchdog`, the CLI (a failed reset already prints the API error), a CHANGELOG entry (release prep).

## Execution result (2026-11-30)

Tasks 0-5 done on branch `feat/ha-nfs-fence`. Lab run with the real code: power-off, cut off from ha-api only (with a write counter), reset with the worker down and up, fence with the worker down; results and the boot-time mount finding are in `docs/ha.md`. Changes to the plan found while running it: the NFS server of the lab moved from `ceph01` to `ctl03` (a worker on ceph01 would take Ceph/LVM jobs from the shared queue); a failed fence lifts the block again (commit 3819f71). Not run: a node cut off from both ha-api and the NFS server.
