# Volume encryption and Networking screens Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans (inline, chosen: no subagents unless Sandy asks). Steps use checkbox syntax.

**Goal:** Encrypted blank data volumes (LUKS, key in key-manager) on LVM, Ceph and NFS, and CLI + dashboard for the Networking features that only have an API.

**Architecture:** block-store-api asks key-manager (new `/internal/secrets` routes, internal token) for a random passphrase and keeps only its id. block-store-worker formats the new volume with `qemu-img create -f luks` (passphrase read from key-manager into a 0600 tmpfs file). compute-worker defines a persistent libvirt `passphrase` secret per key and attaches the disk with `<encryption format='luks'>`. Clone/snapshot-restore copy encrypted blocks and reuse the key id; a key is deleted when no volume or snapshot refers to it.

**Tech Stack:** FastAPI, SQLAlchemy, libvirt-python, qemu-img, React (dashboard), argparse/typer CLI as in `cli/cloudx_cli`.

**Spec:** docs/superpowers/specs/2026-12-01-volume-encryption-design.md

## Global Constraints

- Branch `feat/volume-encryption-networking-ui` from main d036690; no push/PR without Sandy's explicit approval.
- Passphrase never in logs, RabbitMQ messages, `ps` (use a file, not `data=`), API responses or block-store's DB.
- Unencrypted volumes: no key-manager call, same payloads as before (new fields only when set).
- Refuse (400/409, clear message) for encrypted volumes: image source, `bootable`, extend, backup, replication, retype.
- Replies to Sandy in Indonesian; `git add` explicit files only; never print /etc/cloudx conf.

## Review Focus

- Passphrase leak surfaces (logs, ps, messages, responses).
- Half-failed create must not leave an orphan key or an `available` unformatted volume.
- Deleting a volume/snapshot that a clone/snapshot still needs must keep the key.
- Stop/start and live migration of a guest with an encrypted disk.
- Unencrypted path untouched.

---

### Task 1: key-manager internal routes
**Files:** Modify `services/key_manager/app/main.py`; Test `tests/key_manager/test_internal_secrets.py`
**Produces:** `POST /internal/secrets {project_id, name}` -> `{id}` (generates 32 random bytes, base64, secret_type `passphrase`); `GET /internal/secrets/{id}` -> `{id, payload}`; `DELETE /internal/secrets/{id}` -> 204 (idempotent). All guarded by `require_user_or_internal` and refuse a caller that is not admin/internal.
- [ ] Failing tests: create returns an id and the stored payload decrypts to 44 base64 chars; GET returns it; DELETE then GET is 404; a non-admin user token gets 403.
- [ ] Implement; run tests; commit.

### Task 2: block-store data and API surface
**Files:** Create `services/block_store/migrations/versions/block_store_0003_encryption_key.py`, `services/block_store/app/keys.py`; Modify `models.py` (Volume.encryption_key_id, Snapshot.encryption_key_id), `schemas.py` (`VolumeIn.encrypted: bool=False`, `VolumeInternalIn.encrypted`), `serializers.py` (`encrypted` from the key id), `service.py`, `routers/volumes.py`, `routers/volume_actions.py`; Test `tests/block_store/test_volume_encryption.py`
**Produces:** `keys.create(project_id, name) -> str`, `keys.release(db, key_id)` (deletes in key-manager only when no Volume/Snapshot row still has the id).
- [ ] Failing tests: encrypted create stores a key id, casts `create_volume` with `encryption_key_id` and without any passphrase; `encrypted` shows true; image source, `bootable`, extend, backup, replication, retype answer 400/409; clone/snapshot-restore inherit the key id; snapshot rows carry it; key-manager down -> 502 and no volume row; delete/snapshot-delete call `release` which keeps a key still referenced.
- [ ] Implement; the attach/detach payloads to compute-api carry `encryption_key_id` only when set; run tests; commit.

### Task 3: block-store-worker formats volumes
**Files:** Create `services/block_store_worker/app/luks.py`; Modify `app/main.py` (create_volume for blank + clone paths), `drivers/{lvm,ceph,nfs}.py` only if needed; Test `tests/block_store_worker/test_luks_format.py`
**Produces:** `luks.fetch_passphrase(key_id) -> str`, `luks.format(target: str, size_bytes: int, fmt: str, passphrase_file)` building the `qemu-img create` argv, `luks.formatted(key_id)` context manager writing the 0600 tmpfs file and always removing it.
- [ ] Failing tests: argv for block (`-f luks`, size = size_gb GiB - 16 MiB), RBD (`rbd:pool/img:id=..:conf=..`), NFS (`-f qcow2 -o encrypt.format=luks,encrypt.key-secret=k`); passphrase file mode 0600 and removed on error; passphrase absent from argv and logs; a format failure marks the volume error and deletes the new LV/image/file.
- [ ] Implement; run tests; commit.

### Task 4: compute-worker attaches with LUKS
**Files:** Modify `services/compute/app/schemas.py` (`VolumeAttachIn.encryption_key_id`), `routers/server_actions.py` (`_volume_for_worker` drops it when None), `services/compute_worker/app/libvirt_driver.py` (secret define/undefine, `<encryption>` in `disk_device_xml`/`_rbd_disk_element`), `volume_manager.py` (attach/detach), `live_migration.py` (prepare defines secrets for `_volumes` with a key id); Test `tests/compute_worker/test_encrypted_attach.py`
**Produces:** `libvirt_driver.ensure_luks_secret(key_id, passphrase) -> uuid`, `libvirt_driver.drop_luks_secret(key_id)`, `disk_device_xml(..., encryption_secret=None)`; secret UUID = `uuid5(NAMESPACE, key_id)`.
- [ ] Failing tests: XML has `<encryption format='luks'><secret type='passphrase' uuid=.../></encryption>` for block, rbd and file; absent when no key; attach defines the secret before attaching and a failed attach drops it; detach drops it only when no other disk uses it; prepare defines secrets on the target; unencrypted payload and XML unchanged.
- [ ] Implement; run tests; commit.

### Task 5: Volume UI/CLI for encryption, docs
**Files:** Modify `cli/cloudx_cli/commands/storage.py` (`volume create --encrypted`, show the flag), `services/dashboard/frontend/src/pages/{VolumeCreate,Volumes,VolumeDetail}.jsx`, `docs/storage-backends.md`, `docs/feature-comparison.md`; Test `tests/cli/...` matching existing CLI tests.
- [ ] Failing CLI test, implement, build the frontend (`npm run build` must pass), docs rows (Volume encryption done for blank data volumes; list non-goals), commit.

### Task 6: Networking CLI
**Files:** Modify `cli/cloudx_cli/commands/network.py`; Test next to the existing CLI tests
**Produces:** `port set --qos-policy`, `qos dscp-rule add/delete`, `address-scope create/list/show/delete`, `network-segment create/list/delete`, `rbac create/list/delete`, each mapping to the API of PR #174.
- [ ] Failing tests (request path/body per command), implement, commit.

### Task 7: Networking dashboard
**Files:** Create `services/dashboard/frontend/src/pages/{AddressScopes,RbacPolicies}.jsx`; Modify `App.jsx` (routes, menu), `pages/QosPolicies.jsx` (DSCP rules), `pages/NetworkDetail.jsx` (segments tab, RBAC sharing), the port form where ports are edited (QoS policy selector)
- [ ] Implement in the style of `SubnetPools.jsx`; `npm run build` passes; check the pages in the lab dashboard with Playwright if reachable; commit.

### Task 8: Verify and lab
- [ ] Full test suite + CI lint command; build only the changed debs (`build_all(only=[...])`, plus a frontend build for the dashboard package if the lab check needs it); lab check from the spec (encrypt on LVM/Ceph/NFS, stop/start, live migrate, snapshot/restore/clone, key gone after delete, element placement of `<encryption>` in libvirt 10); update memory, vault log, lab log; report to Sandy and ask before push/PR.
