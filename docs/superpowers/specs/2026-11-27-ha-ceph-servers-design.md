# Instance HA for servers with Ceph volumes (design)

Status: proposed 2026-11-27, waiting for approval. Nothing is built.

## Intent

`cloudx ha protect` answers `422 server volumes could not be located` for any server with a Ceph RBD volume, because a
Ceph volume has no `host` in CloudX. Operators of a Ceph-backed cloud (the common case) cannot use instance HA at all.
Goal: a server whose volumes are on Ceph, or on Ceph and on LVM volumes of other nodes, can be protected, fenced and
evacuated like a server with LVM volumes.

Non-goals: NFS/file volumes (also shared storage, different fence, later); turning on `exclusive-lock` for RBD images;
a fence by node IP; changes to ha-watchdog.

Anti-goal: an evacuated copy and the old guest writing to the same image. Fencing must stay before evacuate.

## What the code and the lab showed

- Three places refuse a volume without a host: `ha protect` (`services/ha/app/main.py`), `shared.ha_logic.partition`
  ("volume host unknown") and `monitor.recover` ("host never reported an initiator iqn; cannot fence").
- The only fence is `unexport_volume`: it revokes an iSCSI ACL on the node that owns an LVM volume. Ceph has no ACL.
- RBD images are created with `--image-feature layering` only (`block_store_worker/.../drivers/ceph.py`), so most have
  **no exclusive lock** and `rbd lock ls` shows no owner. Images made by `create_from_source` have the default features.
- `rbd status --format json` shows the **watcher** of an attached image (`172.20.0.178:0/3122052869` on the lab, the
  compute node's address and the client's nonce). Unattached images have none.
- `client.cloudx` has `mon profile rbd`, which Ceph documents as including `osd blocklist`. Not yet run on the lab.

## Approaches

- **A (chosen): blocklist the watchers of the server's images** (`ceph osd blocklist add ADDR`) before evacuate. Exact:
  only the guest's own Ceph client is cut; other guests on the node and the node itself keep their I/O.
- B: blocklist the whole node IP. Simpler, also covers a client whose watch expired, but cuts unprotected guests and
  needs the node's address in ha-api.
- C: drop the refusal and rely on the watchdog. Smallest change, no hard guarantee.

## Design

1. **Ceph volumes count as shared storage.** The HA volume listing reports a marker instead of `None` for a volume with
   `backend` `ceph`. `partition` and `protect` accept it; an LVM volume on the server's own node is still refused, and a
   volume of unknown backend or host still means "cannot prove safe".
2. **Fence for Ceph.** `POST /internal/fence` (block-store) handles a Ceph volume by calling a new worker RPC
   `fence_volume` on any worker (a Ceph volume has no host queue); the worker runs `ceph.fence(image)`: read the
   watchers with `rbd status`, then `ceph osd blocklist add <addr>` for each, using the cluster's `CEPH_USER`/conf/keyring
   as the other rbd calls do. The entry keeps Ceph's default life of one hour.
3. **Result values.** A volume reports `ok` (watchers blocklisted), `no-watcher` (nothing to blocklist) or an error.
   An error still blocks the evacuation and counts as a failed fence attempt, as now. `no-watcher` does not block: it is
   what a powered-off node looks like. `recover` records it in the message of the recovery, in the style of
   "no watchdog seen; old VMs may still run".
4. **The iSCSI initiator name is needed only for LVM volumes.** A server whose volumes are all on Ceph no longer needs
   `initiator_iqn`; a mixed server fences both kinds.
5. **Docs.** `docs/ha.md` loses the Ceph limit and gains a "Ceph servers" paragraph with the hole below;
   `docs/releases` and `CHANGELOG.md` as usual.

## Known hole (to document, not to fix here)

A node cut off from Ceph as well as from ha-api loses its watch after about 30 s, before ha-api fences (60 s + 30 s).
Then there is no watcher to blocklist (`no-watcher`), and the old guest could write again when the node reconnects.
Only ha-watchdog covers this case, as it does today. Enabling `exclusive-lock` on every image would add a second
guard; it is a separate change because it alters image creation and needs a feature enable for existing images.

## Tests

Unit tests first: `partition` and `protect` with a Ceph marker (accepted; LVM on the same host still refused; mixed
server); `recover` with an all-Ceph server and no iqn (fences, evacuates), with `no-watcher` (evacuates, message),
with a fence error (host stays suspect, no evacuate); `ceph.fence` against a stubbed `rbd`/`ceph` (one blocklist call
per watcher, none when there is no watcher, a failing `ceph` raises); the fence endpoint with a Ceph volume.
Lab test, only on instruction: the `client.cloudx` blocklist permission, a protected Ceph server on a cut-off node,
the old guest unable to write after the fence.

## Left to the builder

The exact marker value, the RPC and result field names, the `rbd`/`ceph` JSON parsing, and the wording of messages.
