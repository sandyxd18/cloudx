# Moving local LVM disks off a compute node while servers run: design

Date: 2026-12-04. Approved by Sandy; the limits under Non-goals and Risks may be revisited later.

## Intent

Live migration never copies a disk. A server whose volume is a local LV on the node being emptied is skipped by `cloudx host drain`, so
the node cannot be taken out of service without stopping that server. Copy those disks to another storage node while the server runs.

## Goals

- An attached LVM volume, root disks included, can be moved to the LVM of another storage node while its server is `ACTIVE`.
- `cloudx host drain NODE --move-volumes --target OTHER` empties NODE of running servers: it moves their local volumes to OTHER, then
  live-migrates them to OTHER. It also moves volumes that live on NODE and are attached to running servers elsewhere.
- Without the new flags, `drain` and the API behave as today.

## Non-goals

- Detached volumes and the volumes of `SHUTOFF` servers (a cold cross-node LVM copy does not exist). `drain` lists them as still on NODE.
- Encrypted, multi-attach, replicated volumes, volumes with snapshots, NFS: refused as today.
- Root disks moving between LVM and Ceph. Only LVM to LVM may move a root disk.
- Choosing the target automatically. Cancelling a copy that is running.

## Approaches

| | How | For | Against |
|---|---|---|---|
| **A, proposed** | Move each volume with the online migration that exists (libvirt `blockCopy`, pivot), then do a normal live migration | Reuses a lab-tested path; each step ends in a consistent state; also empties a storage node whose servers run elsewhere | Two steps; between them the disk is read and written over iSCSI |
| B | libvirt block migration (`NON_SHARED_DISK`) inside the live migration | One step, data goes straight to local disk | A second state machine for records and rollback inside live migration; NBD port without encryption; only helps disks of the migrating server |
| C | Nothing; use Ceph where nodes must be emptied | No code | LVM deployments stay stuck |

## Design

**API.** `os-migrate_volume` gets an optional `node`. For an `in-use` LVM volume, `{"host": "block_store@lvm#lvm", "backend": "lvm",
"node": "comp02"}` is accepted when `node` is one of `BLOCK_STORE_LVM_HOSTS` and differs from the volume's node. The root and bootable
refusals are lifted for this case only. The other refusals and the server checks stay. Admin only, because it names a node.
CLI: `cloudx volume migrate VOL --backend lvm --node comp02`.

**block-store worker.** `migrate_volume_online` accepts `lvm` to `lvm` when the request is routed to `node`: it creates the LV there under
the usual name. `finish` already goes to the old node's queue and `abort` to the new one, so each deletes only its own LV.

**compute worker.**
- Both nodes export a target with the same IQN (the name comes from the volume id). `find_session` picks the first session by name, so
  closing the old session could cut the new disk. Match on portal and IQN: read the old disk's path from the domain before the copy and
  log out exactly that session.
- For a root disk, the server's `disk_path` (used by rebuild and unrescue) follows the new path.
- The copy runs in its own thread, as live migration does. Today it runs in the consumer: a long copy stops every other message to that
  node, and a handler that holds its message for tens of minutes risks the broker closing the channel and delivering it again.
- (Found while planning.) Today a restarted worker recovers because the unfinished message is delivered again; a thread acknowledges it
  at once. So the worker writes the request to a small journal file first, removes it after reporting, and at start resumes what is there.
  A copy that had already pivoted (the domain's disk is the new volume) is reported as finished, never copied again.

**CLI `host drain`.** `--move-volumes` requires `--target`. Plan per server: move volumes (one at a time, wait until `in-use` with the new
node; any other outcome fails that server and leaves it where it is), then `live-migrate --host TARGET`. `--dry-run` shows the volumes,
their sizes and what stays behind. A failed live migration after a successful copy leaves the server running on NODE with its disk on
TARGET, which is a working state; running the drain again continues from there.

## Risks to check on the lab

- `updateDeviceFlags` rewriting the root disk in the saved definition: the server must stop, start and reboot afterwards.
- The pivot of a root disk under guest writes.
- Capacity: nothing checks free space or the placement claim on TARGET before copying. `lvcreate` fails cleanly; a refused claim after the
  copy leaves the state described above.
- A copy is a full copy of the volume's size, over the management or iSCSI network. A thin LV arrives as a thick one.

## Tests

Unit tests with the fake libvirt and fake RPC for each refusal and accept case, session matching with two sessions of one IQN, the root
`disk_path` update, and the drain plan. Lab (8 nodes, comp01 and comp02 both storage nodes): LVM-rooted server with an LVM data volume,
checksum before and after, drain, stop/start/reboot, drain back. The case with two sessions of one IQN on one compute node needs a third
storage node; without one it is unit-tested only.
