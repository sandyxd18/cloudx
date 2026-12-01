# Volume encryption and Networking screens: design

Status: scope approved by Sandy ("oke saya rasa cukup", 2026-12-01); this design is for her approval before the plan. One PR,
two parts: (A) encrypted data volumes through key-manager, (B) dashboard and CLI for the Networking features that only have an
API today. Part B goes in its own commits.

## Why

`docs/feature-comparison.md` lists "Volume encryption: the `encrypted` field is always false; key-manager is not wired in".
`serializers.py` hard-codes `"encrypted": False`; there is no column, key or code path. Separately, the Networking work of
PR #174 (QoS policy on a port, address scopes, segments, RBAC policies) can only be used through the API.

## Part A: encrypted data volumes

### Goals

- `POST /volumes` accepts `encrypted: true`. The volume is a LUKS container; the guest sees a plain disk.
- The key is a random passphrase held in key-manager (per project, Fernet at rest there). It never travels over RabbitMQ and
  is never stored in block-store's database; only its id (`encryption_key_id`) is.
- Works for LVM, Ceph (RBD) and NFS (qcow2 file) volumes, attach, detach, delete, snapshot, restore from snapshot and clone.
- A volume that is attached keeps working across guest stop/start, reboot and live migration.

### Non-goals (answered with HTTP 400/409 and a line in `feature-comparison.md`)

- Volumes created from an image and boot-from-volume (the image would have to be written into the LUKS container).
- Extend, backup/restore to the object store, replication and retype of an encrypted volume.
- Encryption of root disks, ephemeral disks (not developed), and key rotation.

### Approaches

1. **libvirt/QEMU native LUKS (chosen).** The volume is formatted with `qemu-img create -f luks` and attached with
   `<encryption format='luks'><secret type='passphrase' uuid=…/></encryption>`. One mechanism for LV block devices, RBD
   (network disk) and qcow2/raw files; no `dm-crypt` device on the compute node, nothing to tear down on detach; libvirt and
   QEMU in the lab (10.0, 8.2.2) support it. The same pattern is already used for the cephx secret.
2. `cryptsetup` + device-mapper on the compute node (the Cinder iSCSI path). Needs a mapped device per volume on every compute
   node, does not work for RBD without krbd, and leaves mappings behind when a node dies. Rejected.
3. Encrypt inside the guest. The platform would not control the key. Rejected.

### Design

- **Data.** `block_store_volumes.encryption_key_id` (nullable) and `block_store_snapshots.encryption_key_id`; `encrypted` in the
  API is `encryption_key_id is not None`. Migration `block_store_00NN` (idempotent like the others).
- **key-manager.** New service-to-service routes guarded by `require_user_or_internal` (never open):
  `POST /internal/secrets` (generate 32 random bytes, base64; `project_id` in the body), `GET /internal/secrets/{id}`,
  `DELETE /internal/secrets/{id}`. Callers send `internal_headers()`; the existing user routes are unchanged.
- **Create.** block-store-api asks key-manager for a key and stores the id; the create cast carries `encryption_key_id`. If
  key-manager is unreachable the request fails (502) and nothing is stored. block-store-worker fetches the passphrase
  from key-manager (catalog URL, internal token), writes it to a 0600 file on tmpfs, formats the device with
  `qemu-img create --object secret,id=k,file=… -f luks -o key-secret=k` (LV, RBD via `rbd:` URL, NFS file) and removes the
  file. The usable size is `size_gb` minus the LUKS header (16 MiB); documented.
- **Clone and snapshot restore** copy encrypted blocks (`dd`, `rbd clone`, file copy), so the new volume reuses the key id.
  A key is deleted only when no volume and no snapshot refers to it (reference count in block-store).
- **Attach.** block-store-api sends `encryption_key_id` in the attach payload; compute-worker fetches the passphrase, defines a
  libvirt secret (`virsh secret-define`, UUID derived from the key id so it is stable, value set with `secret-set-value`) and
  attaches the disk with the `<encryption>` element. Detach undefines the secret when no other disk of the node uses it.
  The secret is persistent (not ephemeral) so a stop/start of the guest works without block-store; it is root-only on the
  node, the same exposure as Nova's. Documented.
- **Live migration.** Before migrating, the source node asks the target (RPC) to define the secrets of the guest's encrypted
  disks, as the cephx secret UUID is already rewritten for the target.
- **Quota/visibility** unchanged. A user who cannot read the key-manager secret cannot attach: the internal route acts for the
  volume's project.

### Review focus

- The passphrase must not appear in logs, RabbitMQ messages, `ps` output (use a file, not `data=`), API responses or the DB.
- Failure half-way (format fails, attach fails) must not leave an orphan key or a half-formatted volume marked available.
- Deleting a volume that has a clone or snapshot must not delete the key they still need.
- Starting a stopped guest and live-migrating one with an encrypted disk.
- Unencrypted volumes behave exactly as before (no extra call to key-manager).

### Lab check

Create an encrypted volume on each backend, attach to a guest, write data, verify on the storage side that the bytes are not
plain text (`strings` on the LV / `rbd export` / file), stop/start the guest, live-migrate it, snapshot, restore and clone,
delete everything and check the key is gone from key-manager.

## Part B: Networking screens and CLI

- **CLI** (`cli/cloudx_cli/commands/network.py`, same style as the existing commands): `qos-policy` attach/detach on a port
  (`port set --qos-policy`) and DSCP rules; `address-scope` create/list/show/delete; `network-segment` create/list/delete;
  `rbac` create/list/delete. Sub-parsers and output follow `subnet-pool` and `qos`.
- **Dashboard** (`services/dashboard/frontend/src`): a QoS policy selector on the port form and in the policy page (DSCP rules next
  to bandwidth rules, in `QosPolicies.jsx`); new pages for address scopes and RBAC policies and a segments tab on
  `NetworkDetail.jsx`, in the style of `SubnetPools.jsx`; an "Encrypted" checkbox on `VolumeCreate.jsx` and a lock mark on
  `Volumes.jsx` / `VolumeDetail.jsx` (part A).
- Only the API that exists is used; no backend change in part B.

## Left to the builder

File names of the migration and the new pages, the exact helper layout in block-store-worker, wording of the error messages,
and the unit tests (key-manager routes, worker format call, payload carries only the id, refcount, CLI parsing).
