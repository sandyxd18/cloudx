# Instance HA for servers with NFS volumes Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `cloudx ha protect` accepts a server whose volumes are on the NFS backend, and ha-api evacuates it without an active fence, and the compute-worker of the new node retries the domain start until the old node's file lock is free.

**Architecture:** An NFS volume has no `host`, so the HA volume listing reports a marker `SHARED_NFS` for it, as `SHARED_CEPH` does for Ceph. `POST /internal/fence` answers `no-fence` for an NFS volume (nothing to cut off); `recover` notes it and does not block. A server with an NFS volume is evacuated again while it ends `ERROR` (file still locked), up to a window.

**Tech Stack:** Python 3.12, FastAPI services (`services/ha`, `services/block_store`, `services/shared`), pytest.

**Spec:** `docs/superpowers/specs/2026-11-29-ha-nfs-volumes-design.md` (phase 1). Phase 0 (NFS server on the lab, backend lifecycle, three lock measurements) is a lab task done on instruction after these tasks; its numbers set the default of `NFS_LOCK_WAIT`.

## Global Constraints

- Marker value: `SHARED_NFS = "(nfs)"` in `services/shared/ha_logic.py`, next to `SHARED_CEPH = "(ceph)"`.
- Fence result string for an NFS volume: `no-fence`. It never blocks an evacuation. Any other result besides `ok`, `no-watcher`, `no-fence` still raises `Failure("fence failed: ...")`.
- Recovery note text: `no NFS fence for <ids>; only the image lock and the watchdog stop an old guest`.
- `initiator_iqn` stays required only for a server with a volume that is neither Ceph nor NFS.
- Servers without an NFS volume keep exactly one evacuate attempt.
- Add `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>` and `Claude-Session: https://claude.ai/code/session_01MZEsa7JRZTzwH58j5UDFfK` to each commit; `git add` explicit files only (many untracked files in this repo belong to the user).
- CI lint: `ruff check services cli tests --select F401,F811,F821,F841 --exclude "node_modules,migrations/versions"`.

## Review Focus

- A volume whose backend is `NFS` or `nfs` in any case, and a volume of unknown backend with no host: the first is shared, the second still refused (`volume host unknown`).
- An NFS server whose evacuate call itself raises (409 etc.): recorded `failed` at once, no retry loop.
- An NFS server that never leaves `ERROR`: stops at the window and is `failed` with a message naming the window; the host stays `fenced` as before.
- A `SHUTOFF` NFS server: waits for `SHUTOFF`, not `ACTIVE`, and still retries on `ERROR`.
- An NFS volume next to an LVM volume with no `initiator_iqn`: skipped (`cannot fence`), not evacuated.

---

### Task 1: NFS volumes count as shared storage

**Files:**
- Modify: `services/shared/ha_logic.py` (add `SHARED_NFS`, `SHARED`)
- Modify: `services/ha/app/monitor.py` (`Api.server_volume_hosts`, the `needs` line in `recover`)
- Test: `tests/ha/test_ha_nfs_api.py` (new), `tests/ha/test_ha_logic.py`, `tests/ha/test_ha_api.py`

**Interfaces:**
- Produces: `shared.ha_logic.SHARED_NFS == "(nfs)"`; `shared.ha_logic.SHARED = (SHARED_CEPH, SHARED_NFS)`; `Api.server_volume_hosts(sid)` returns `SHARED_NFS` for a volume with backend `nfs` (any case) and no host.

- [ ] **Step 1: Write the failing tests**
  - `tests/ha/test_ha_nfs_api.py::test_an_nfs_volume_is_reported_as_shared_storage`: fake `Api.call` returning volumes `[{"attached_to_server_id": "s1", "backend": "NFS", "host": None}, {"attached_to_server_id": "s1", "backend": "lvm", "host": "n2"}, {"attached_to_server_id": "s1", "backend": "lvm", "host": None}]`; assert `server_volume_hosts("s1") == [SHARED_NFS, "n2", None]` (follow `tests/ha/test_ha_ceph_api.py` for how `Api.call` is replaced).
  - `tests/ha/test_ha_logic.py`: `partition` with `vols = {"nfs": [SHARED_NFS], "mixed": [SHARED_NFS, "h3"], "mixed-bad": [SHARED_NFS, "h1"], "unknown": [SHARED_NFS, None]}` on dead host `h1`: `nfs` and `mixed` evacuate; `mixed-bad` skipped `volume on failed host`; `unknown` skipped `volume host unknown`.
  - `tests/ha/test_ha_api.py`: `ha protect` of a server with `ha.fake.vols = [SHARED_NFS]` is accepted; `[SHARED_NFS, None]` is refused 422 (copy the Ceph cases at lines 79-88).

- [ ] **Step 2: Run them to see them fail**
  Run: `python -m pytest tests/ha/test_ha_nfs_api.py tests/ha/test_ha_logic.py tests/ha/test_ha_api.py -q -p no:warnings`
  Expected: ImportError on `SHARED_NFS` first. Add only the constant, run again, and see the behavioural failures (`server_volume_hosts` returns `None`).

- [ ] **Step 3: Implement**
  - `ha_logic.py`: `SHARED_NFS = "(nfs)"` and `SHARED = (SHARED_CEPH, SHARED_NFS)`.
  - `monitor.py` `server_volume_hosts`: for a volume with no `host`, return `SHARED_CEPH` when `backend.lower() == "ceph"`, `SHARED_NFS` when `"nfs"`, else `None`.
  - `recover`: `needs = [sid for sid in ok if any(x not in SHARED for x in vol_hosts[sid])]`; import `SHARED`.

- [ ] **Step 4: Run them to see them pass**
  Run: `python -m pytest tests/ha -q -p no:warnings`
  Expected: all pass.

- [ ] **Step 5: Commit** (`feat(ha): count NFS volumes as shared storage`), files: the three test files, `ha_logic.py`, `monitor.py`.

### Task 2: Fence answers `no-fence` for an NFS volume

**Files:**
- Modify: `services/block_store/app/routers/volumes.py` (`/internal/fence`)
- Modify: `services/ha/app/monitor.py` (`Api.fence`, `recover` note)
- Test: `tests/block_store/test_fence_nfs.py` (new), `tests/ha/test_ha_monitor.py`, `tests/ha/test_ha_ceph_api.py` (the assertions on `Api.fence`'s return value)

**Interfaces:**
- Consumes: Task 1's `SHARED_NFS`.
- Produces: `POST /internal/fence` result `no-fence` for a volume with backend `nfs` (no worker call, no iqn needed). `Api.fence(iqn: str, volume_ids: list[str]) -> dict[str, str]` returns `{volume_id: result}` for every result that is not `ok` (so `no-watcher` and `no-fence`), and raises `Failure` for any other result.

- [ ] **Step 1: Write the failing tests**
  - `tests/block_store/test_fence_nfs.py` (model on `tests/block_store/test_fence_ceph.py`): an NFS volume with `initiator_iqn` missing answers `{"results": {vid: "no-fence"}}` and `clients.call_worker` is never called; a Ceph and an NFS volume in one request give `no-watcher`/`ok` and `no-fence` independently.
  - `tests/ha/test_ha_monitor.py`: extend `Fake.fence` to return `{i: "no-watcher" for i in self.unfenced} | {i: "no-fence" for i in self.nofence}` with a new `self.nofence = []`; tests: (a) `api.vh["ok"] = [SHARED_NFS]`, `initiator_iqn = None`, `cycle` twice: calls are `force_down, fence, evacuate`, recovery `done`; (b) with `api.nofence = ["vol-ok"]` the recovery message contains `no NFS fence for vol-ok`; (c) `[SHARED_NFS, "h2"]` with no iqn is `skipped` with `initiator iqn`.
  - `tests/ha/test_ha_ceph_api.py`: change the assertions that expected a list from `Api.fence` to the dict; add one for `no-fence`.

- [ ] **Step 2: Run them to see them fail**
  Run: `python -m pytest tests/block_store/test_fence_nfs.py tests/ha -q -p no:warnings`
  Expected: FAIL (`/internal/fence` tries `call_worker` for the NFS volume; `fence` returns a list).

- [ ] **Step 3: Implement**
  - `volumes.py`: in the loop, before the iqn check, `if (volume.backend or "").lower() == "nfs": results[vid] = "no-fence"; continue`. Update the docstring (now four results).
  - `monitor.py` `Api.fence`: `bad = {k: v for k, v in res.items() if v not in ("ok", "no-watcher", "no-fence")}`; raise if any; return `{k: v for k, v in res.items() if v != "ok"}`.
  - `recover`: `unfenced = api.fence(...)` is now a dict; per server build the note from the ids whose result is `no-watcher` (existing Ceph text) and the ids whose result is `no-fence` (text from Global Constraints); both can appear in one note, joined with `; `.

- [ ] **Step 4: Run them to see them pass**
  Run: `python -m pytest tests/block_store tests/ha -q -p no:warnings`
  Expected: all pass.

- [ ] **Step 5: Commit** (`feat(ha): the fence of an NFS volume answers no-fence`).

### Task 3: Start the domain again while the file is still locked (changed after phase 0)

Phase 0 on the lab showed that the ha-api retry first planned here cannot work: after the first evacuation compute-api has already moved the server to the new (live) host, and a second `evacuate` is refused (`409 host X must be forced down first`); the server stays `ERROR` with no domain. The retry moved to the compute-worker of the new node. The ha-api retry (`_evacuate_nfs`, `HA_NFS_LOCK_WAIT`) was built, shown wrong on the lab and reverted.

**Files:**
- Modify: `services/compute_worker/app/libvirt_driver.py` (`START_LOCK_WAIT`, `START_LOCK_RETRY`, `_image_locked`, `define_and_start`)
- Test: `tests/compute_worker/test_start_lock_retry.py`

**Interfaces:**
- Produces: `START_LOCK_WAIT = int(os.getenv("COMPUTE_START_LOCK_WAIT", "150"))` (seconds; lab: lock free 63 to 94 s after a power-off), `START_LOCK_RETRY = 5`; `define_and_start(xml)` defines the domain once and calls `domain.create()` in a loop; an error whose text contains `Is another process using the image` is retried every 5 s until the window ends, then raised; any other error is raised at once.

- [x] **Step 1: Tests** (fake clock): a lock error then success starts the domain; a lock error for the whole window raises; another error is not retried; the connection is closed in every case.
- [x] **Step 2: Implement** as above. ha-api waits `VERIFY = 300` s for `ACTIVE`, so the 150 s window fits.
- [x] **Step 3: Commit** (`feat(compute-worker): start a domain again while its disk file is locked by another node`).

### Task 4: Documentation, CHANGELOG and the full suite

**Files:**
- Modify: `docs/ha.md` (section "Servers on NFS"; flow step on the fence; the limit list), `docs/storage-backends.md` (the NFS paragraph), `CHANGELOG.md` (Unreleased, Added)
- Test: whole suite

- [ ] **Step 1: Write the docs.** `docs/ha.md`: the three guards (qemu image lock, lease, watchdog), what each failure does, the hole (node cut off from the NFS server as well), that the lock behaviour and timings are not yet measured on a lab (the lab section is filled in after phase 0), the `COMPUTE_START_LOCK_WAIT` setting. `docs/storage-backends.md`: keep the "not run on this release" warning and add that HA protects NFS servers only in the way `docs/ha.md` describes. `CHANGELOG.md`: one Added entry, with "unit tests only" until phase 0 is done.

- [ ] **Step 2: Run lint and the full suite**
  Run: `ruff check services cli tests --select F401,F811,F821,F841 --exclude "node_modules,migrations/versions"` then `python -m pytest tests -q -p no:warnings -n 8`
  Expected: lint clean; only the two known failures (`tests/docs/test_doc_commands.py` for the untracked `docs/fase6-orchestration-vpc-bgp.md`, `tests/scripts/test_shell_scripts.py::test_cleanup_scripts_dry_run`).

- [ ] **Step 3: Commit** (`docs(ha): servers on NFS volumes`), then stop: phase 0 (lab) and the PR wait for the user's go-ahead.
