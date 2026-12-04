# Moving Local LVM Disks While Servers Run: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** `cloudx host drain NODE --move-volumes --target OTHER` moves the local LVM volumes of running servers to OTHER and live-migrates them.

**Architecture:** extend the existing online volume migration (block-store makes the new LV, the compute worker `blockCopy`s and pivots)
to LVM -> LVM on a named node; the drain command chains it with the existing live migration.

**Tech Stack:** FastAPI services, AMQP workers, libvirt (faked in tests), click CLI, pytest.

**Spec:** `docs/superpowers/specs/2026-12-04-block-live-migration-design.md`

## Global Constraints

- Without `node` / `--move-volumes`, behaviour is unchanged.
- Naming a node is admin only. `node` must be in `BLOCK_STORE_LVM_HOSTS` and differ from the volume's node.
- Encrypted, multi-attach, replicated, snapshotted, NFS volumes stay refused. A root or bootable volume only LVM -> LVM.
- Never close an iSCSI session by volume id alone while two copies of a volume exist: match portal and IQN.
- No new database column.

## Review Focus

- A failed copy on a node that reaches both LVs over iSCSI closes only the new session (Task 3).
- A worker restarted after the pivot reports success and never copies or deletes the disk the guest uses (Task 4).
- `drain` with a volume that fails to move leaves that server unmigrated and says so (Task 6).
- A member naming a node gets 403 and nothing changes (Task 1).
- Server deleted or stopped mid-copy: the copy fails and the record returns (existing failure path; lab, Task 8).

---

### Task 1: block-store API accepts LVM -> LVM with `node`

**Files:** `services/block_store/app/routers/volume_actions.py`, `services/block_store/app/service.py`; test `tests/block_store/test_online_migration_api.py`.

**Produces:** `service.lvm_hosts() -> list[str]`; cast `migrate_volume_online` payload gains `"node": str | None`, `"root": bool`;
for LVM -> LVM, `"host" == node`.

- [ ] Tests: accept (data and root/bootable volume); refuse member (403), unknown node, same node, volume without host, `node` with a Ceph
  target, `node` on a volume that is not `in-use` (400), root volume LVM -> Ceph still refused.
- [ ] Red, implement, green, commit.

### Task 2: block-store worker makes the LV on the other node

**Files:** `services/block_store_worker/app/main.py`; test `tests/block_store_worker/test_online_migration.py`.

**Consumes:** `node`, `root` from Task 1. **Produces:** `migrate_attached_volume` payload gains `"root": bool`.

- [ ] Tests: `lvm` -> `lvm` with `node == BLOCK_STORE_HOST` and `source_host` another creates and casts; refused when `node` is missing,
  is not this host, or equals `source_host`; `root` is passed on.
- [ ] Red, implement, green, commit.

### Task 3: compute closes the right session

**Files:** `services/compute_worker/app/{iscsi.py,volume_manager.py,libvirt_driver.py}`; tests `tests/compute_worker/test_migrate_attached_volume.py`, `test_iscsi_volumes.py`.

**Produces:** `iscsi.session_of(path) -> tuple[str, str] | None`; `libvirt_driver.disk_source(name, target_dev) -> str | None`;
`volume_manager.disconnect(volume_id, host, rpc, session: tuple | None = None)`.

- [ ] Tests: `session_of` parses a by-path device and rejects `/dev/vg/x`; success logs out the session of the path the domain had before the
  copy; failure logs out the session of the new device; remote old and remote new with the old path unreadable logs out nothing and warns.
- [ ] Red, implement, green, commit.

### Task 4: compute runs the copy in a thread, journals it, resumes it, moves `disk_path`

**Files:** `services/compute_worker/app/{main.py,volume_manager.py,config.py}`; test `tests/compute_worker/test_migrate_attached_volume.py`.

**Produces:** `volume_manager.JOURNAL_DIR: Path`; `volume_manager.journal(payload)`, `forget(volume_id)`, `pending() -> list[dict]`;
`migrate_attached_volume(payload, rpc, update_server=None)`; `main.resume_volume_migrations()`.

- [ ] Tests: the handler journals before returning and the thread removes the entry after reporting; a root volume casts
  `update_server {disk_path}`; a data volume does not; a resumed entry whose domain disk already is the new volume copies nothing, updates the
  saved definition and casts finish; otherwise it copies; a broken journal file is logged and skipped.
- [ ] Red, implement, green, commit.

### Task 5: `cloudx volume migrate --node`

**Files:** `cli/cloudx_cli/commands/storage.py`; test `tests/cli/test_volume_migrate.py`.

- [ ] Tests: `--backend lvm --node comp02` sends `{"host","backend","node"}`; `--node` with `--backend ceph` is a usage error.
- [ ] Red, implement, green, commit.

### Task 6: `cloudx host drain --move-volumes --target`

**Files:** `cli/cloudx_cli/commands/host.py`; test `tests/cli/test_host_drain.py`.

**Produces:** `plan_drain(node, servers, volumes, target=None)`; entries may carry `volumes: list[dict]` and action `move-volumes`;
`left_behind(node, plan, volumes) -> list[dict]`. Option `--volume-timeout` (default 21600).

- [ ] Tests: flags need each other, target differs from node; plan for a local server, a remote server with a volume on the node, a SHUTOFF
  server and a detached volume; volumes move one at a time and `live-migrate` is posted with `{"host": target}` only after all succeeded; a
  failed move (back `in-use` on the old node) posts no live migration; `--dry-run` lists volumes, sizes and what stays; exit 1 when anything stays.
- [ ] Red, implement, green, commit.

### Task 7: Docs

- [ ] `docs/live-migration.md`, `docs/storage-backends.md`, `docs/feature-comparison.md`; doc command check; commit.

### Task 8: Lab (ask Sandy before installing packages)

- [ ] LVM-rooted server with an LVM data volume on comp01: checksum, `drain comp01 --move-volumes --target comp02`, checksum, stop/start/reboot,
  drain back; delete a server mid-copy; restart the compute worker mid-copy.
