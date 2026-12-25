# Storage backends

Some CloudX services can keep their data in more than one place. This page lists them, says how the backend is chosen, what each choice needs, and what has been run. How many machines and disks a whole deployment needs is in [scenarios.md](scenarios.md).

## Overview

| Service | Backends | Chosen by | Documented in | Run |
|---|---|---|---|---|
| Block store (volumes, root disks) | LVM (iSCSI between nodes), Ceph RBD, NFS | The volume type (`--backend`), and three switches in `cloudx.conf` | [quickstart.md](quickstart.md), [tutorials/multi-node.md](tutorials/multi-node.md), [tutorials/ceph.md](tutorials/ceph.md) | LVM on one machine and on three. Ceph on a six-node lab, with an earlier build. NFS: no. Mixed: no |
| Compute (root disk of a VM) | LVM block device, RBD image, qcow2 file | Detected from the path of the volume | – | Follows the block store: LVM and RBD |
| Image | Files, or MinIO (S3) | `image_storage_backend` in `image-api.conf`; one for the whole service | [image-storage.md](image-storage.md) | Files. MinIO: no run recorded |
| Object store | Local directory (`filesystem`), or S3 (MinIO, AWS S3, Ceph Object Gateway) | The bucket type of each bucket | See [Object store](#object-store) below | No run recorded |
| File store | Thin LVM on a node, or Ceph RBD, both behind NFS-Ganesha or Samba | The type of the share network (`--type`), and `file_store_types` on each node | [file-store.md](file-store.md) | Both, on two nodes of the HA lab |
| Volume backups | MinIO (S3) | – | [snapshot.md](snapshot.md) | No run recorded |

Services that have one backend only: DNS (BIND), containers (Docker), networking (OVN and Open vSwitch), and virtualization (libvirt and QEMU). The load balancer uses OVN for L4 and HAProxy for L7 listeners; that is not a choice.

## Block store

Three drivers exist. Each is a switch in `/etc/cloudx/cloudx.conf`, read by `block-store-api` and by `block-store-worker`:

| Switch | Default in the code | In the packaged `cloudx.conf` |
|---|---|---|
| `storage_lvm_driver` | `false` | `true` |
| `storage_ceph_rbd_driver` | `false` | not set |
| `storage_nfs_driver` | `true` | not set |

A volume belongs to a volume type, and the type names its backend:

```bash
cloudx volume-type create gp2 --backend lvm --disk-type sata_ssd --max-iops 3000 --max-throughput 125
cloudx volume-type create ceph-rbd --backend ceph --disk-type sata_hdd
```

`cloudx volume-type set TYPE --max-iops N --max-throughput MB` changes the limits of a type. A volume of that type that is attached now follows at once: an LVM or NFS disk (the root disk too) is re-throttled by libvirt on the node that runs the server, live and in the saved definition, and a Ceph volume has the limits on its image replaced. A volume that is not attached takes them at its next attach, and so does one whose server is not on a node yet or when the message broker is down.

The API refuses a volume type whose driver is switched off (`LVM driver is disabled (STORAGE_LVM_DRIVER=false)`, and the same for Ceph and NFS).

| | LVM | Ceph RBD |
|---|---|---|
| What stores the data | A volume group on a disk of each storage node | A Ceph cluster (pools `volumes`, `images`, `vms`) |
| Machines | One, or several storage nodes | Three Ceph nodes at least |
| Per node setup | `cloudx-setup-storage` on every node that holds volumes | `ceph-common`, `ceph.conf`, the `client.cloudx` keyring on the block store node and on every compute node, and `cloudx-setup-ceph-secret` on the compute nodes |
| How a VM reaches the volume | Local block device, or iSCSI from the node that holds it | QEMU opens the RBD image over the network, no iSCSI |
| Where a volume lives | On one node: the API picks the storage node with the least allocated space from `block_store_lvm_hosts` | In the cluster, on no particular node |
| Snapshots and clones | LVM snapshots and copies | RBD snapshots and clones |
| Guide | [quickstart.md](quickstart.md), [tutorials/multi-node.md](tutorials/multi-node.md) | [tutorials/ceph.md](tutorials/ceph.md) |

NFS volumes were run on the lab on 2026-11-29: create, boot from one, attach, snapshot, restore, clone and delete work, with an NFS server on a storage node (`nfs-kernel-server`, export with `no_root_squash`) mounted at `STORAGE_NFS_DIR` on every node that runs block-store-worker or compute-worker. The package guides do not set the server up (only [tarball-install.md](tarball-install.md) does); CloudX does not manage the export. Instance HA accepts servers with NFS volumes in the way `docs/ha.md` ("Servers on NFS") describes. With `storage_nfs_fence` on the NFS server's worker, a failed node can be cut off from the server before its protected servers are evacuated: [ha.md](ha.md#fence-at-the-nfs-server).

The compute side needs no setting for the backend: it looks at the path of the volume and builds an LVM, RBD or file disk for libvirt.

**A new LVM volume starts empty.** The worker writes zeroes over every new thick LV, and over the part an LV grows by, before a
volume uses it (`blkdiscard --zeroout`). Without this, a new volume held what a deleted volume of any project had written on the
same extents: LVs are removed without a wipe, and `lvcreate -Z y` zeroes only the first 4 KiB. Until 2026-12-15 (v2.0.0) it did,
so a cloud that ran an older release may still have such data on its free extents; the new zeroing covers it, as every new
volume is zeroed. A volume create or extend takes as long as the disk needs to write the zeroes. On the lab a 5 GB volume was ready in
about 2 s, as the disk writes the zeroes itself; a disk that cannot may need many seconds per GB (the worker allows up to
50 s per GB). Thin LVs and Ceph and NFS volumes start empty without it.

### Volumes from an image

Every server boots from a volume, so `cloudx server create --image IMG` makes a volume from the image first.

- **Ceph.** The first volume of an image converts the image to raw once, into a base RBD in the volume pool
  (`img-<image id without dashes>`, with a protected snapshot `base` and the image's id and checksum in its metadata).
  That volume and every later one is a copy-on-write clone of the base, so it is made in seconds with no download and no
  conversion. Backups, migrations and copies of a clone read through the base and get the whole disk. The base stays
  while any volume depends on it, also after the image is deleted. It is removed when the last of those volumes is
  deleted, or by the worker's reconciler (every 60 s, `reconcile_interval_seconds`) once the image is gone and nothing
  depends on it. A base whose checksum no longer matches the image is not used: the volume is then a full copy. Set
  `ceph_image_clone = false` in `block-store-worker.conf` to make every volume a full copy, with no base.
  `rbd ls volumes | grep ^img-` lists the bases.
- **LVM and NFS.** The image is converted into the logical volume or the qcow2 file each time.
- **Node image cache (all backends).** The worker keeps the images it downloaded in `image_cache_dir`
  (default `/var/lib/cloudx/image-cache`) up to `image_cache_max_gb` (default 20; `0` turns the cache off), checked
  against the image's SHA-256. When it is full, the images used longest ago are dropped; an image larger than the
  cache is not kept. Cached files of deleted images are dropped by the reconciler.
- A volume smaller than the image is refused (`the volume (N GB) is smaller than the image (M GB)`). Before
  2026-12-11 Ceph cut such a volume to the size asked for.

### Sharing volumes between nodes, and moving VMs

LVM nodes do not share a disk. A volume lives on the one node whose volume group holds it. A VM on another node reaches it over iSCSI: the storage node publishes the volume at `iscsi_portal_ip` on port 3260 and lets in only the initiator name of the compute node that attaches it. A VM on the node that holds the volume uses the block device directly.

- The storage node of a new LVM volume is the one with the least allocated space among `block_store_lvm_hosts`. It is not the node where the VM runs, so a VM on one node can well have its root volume on the other.
- CloudX does not require or set up a separate network interface for iSCSI. `iscsi_portal_ip` is only the address that compute nodes are told to connect to; the lab used the management address. An address on a storage network should work the same way, but no guide describes it and it was not tried.
- Instance HA restarts a protected VM on another compute node when its node dies. The disk is reached over iSCSI from the storage node, so this works only when that node is still alive. A VM with a root or data volume on the dead node is skipped ([ha.md](ha.md)).
- Live migration works for a server whose LVM volumes the target can reach over iSCSI, including a volume on the node the server leaves (the target then logs in to the source node). `cloudx host drain` does not move a server whose volume is on the node being emptied, unless `--move-volumes --target NODE` first copies that volume to NODE while the server runs. See [live-migration.md](live-migration.md), which also says what was tested on a lab. Cold migration (`POST /servers/{id}/migrate`, which restarts the server on the target node) and evacuate were tried in a lab with LVM data volumes that switch between local and iSCSI.
- A volume can keep a replica on the LVM of another node, on Ceph or on NFS, synced by hand or on a schedule; a failover makes the replica the volume ([Volume replication](#volume-replication)). It is a copy as of the last sync, not a mirror.

With Ceph RBD the disk is reachable from every compute node, so a VM can restart on any node as long as the cluster is healthy, and none of the limits above for LVM apply. Live migration works with RBD disks too, without iSCSI ([live-migration.md](live-migration.md)).

### Using LVM and Ceph together

Not tested. Do not rely on it yet: use one backend per cloud.

What the code shows, and what the test has to settle:

- Volume types carry the backend, so one cloud can have an LVM type and a Ceph type, and the API accepts both when both drivers are on.
- A new LVM volume gets a storage node (`block_store_lvm_hosts`), and its requests go to that node's own queue. A Ceph volume gets no node, so its requests go to the queue named `block-store`, which every `block-store-worker` reads.
- A worker does not check that the driver of the backend named in a request is switched on at its own node.
- So in a cloud with nodes that serve LVM only and one node with Ceph, a Ceph request may reach a node that has no Ceph configuration, and the volume would end up in `ERROR`. This is a reading of the code, not an observation.

The test should answer: does a Ceph request reach the wrong worker, what happens to LVM and Ceph volumes next to each other (create, attach, snapshot, clone, delete, boot from volume), and what the documentation should tell the operator to configure on each node. The multi-node requirements for this test are in [scenarios.md](scenarios.md), scenario D once it has been run.

### Encrypted volumes

`cloudx volume create NAME --size N --encrypted` (or `"encrypted": true` in `POST /volumes`, or the checkbox in the dashboard) makes a
LUKS-encrypted volume: blank, or from an image with `--image` (bootable). `cloudx server create ... --encrypted-root` (or
`"encrypted_root": true`, or "Encrypt the root disk" when launching in the dashboard) gives a server an encrypted root volume made
from its image. It works on LVM, Ceph and NFS.

- **Key.** block-store asks key-manager for a random 256-bit passphrase. Only the id of that secret is stored on the volume. The worker
  that formats the volume and the compute node that attaches it read the passphrase from key-manager with the internal token. It is never in
  a message, a log line or an API answer. The compute node hands it to libvirt as a persistent secret (root-only on that node, kept
  while the volume is attached so that a stopped guest can start again, dropped on detach). key-manager must be running and reachable.
- **Format.** LUKS1, which is what QEMU 8.2 writes. The header takes about 2 MiB, so on LVM the guest sees a little less than `--size`
  (2 GiB shows as 2145415168 bytes).
- **Copies.** A clone of an encrypted volume, a snapshot of it, a volume restored from that snapshot and a backup of it (and the volume
  restored from the backup) are encrypted with the same key. The key is deleted when the last volume, snapshot or backup that uses it
  is deleted, so a backup keeps the key alive after its volume is gone.
- **Extend.** `cloudx volume extend` works on a detached encrypted volume like on any other: the logical volume, RBD image or qcow2 file
  grows and the guest sees the new size minus the header. The LUKS container runs to the end of the device, so nothing inside it is
  rewritten. As for every volume, an attached volume cannot be extended.
- **From an image.** The worker formats the container and writes the image (from the node's image cache) into it through the LUKS
  layer. On Ceph this is a full copy, never a clone of the image's base: the encrypted bytes differ per key. The image must fit what
  the guest will see (on LVM the volume minus the header), else the volume is refused.
- **Backup.** `cloudx backup create` on an encrypted volume uploads the container as it is on the volume (the bytes in the backup
  bucket are as unreadable as the volume), and a restore writes it back into a new volume that uses the same key. On NFS the backup is
  the encrypted qcow2 copy of one moment (made by libvirt while the guest runs) and a restore copies that file as it is.
- **Running guests.** Attach, detach, stop, start and live migration work as for any volume. The target node of a live migration reads the
  key before the guest arrives. An encrypted root disk also survives stop/start, cold migration, resize, evacuation and shelve/unshelve:
  every node that builds the guest defines the key's libvirt secret first, and deleting the server drops it.
- **Retype.** `cloudx volume retype VOL TYPE --encrypt` (or `--decrypt`; `{"os-retype": {"new_type": T, "encrypted": true}}`) copies a
  detached volume without snapshots into a new volume with (or without) LUKS, on the same backend, and puts it in the place of the old
  one under the same name. The volume is `retyping` meanwhile; when the copy fails it is `available` again as it was, with the reason
  in `error_message`. Encrypting makes a new key; decrypting deletes the old key unless a backup or a clone still uses it. A retype
  that only changes the type works on encrypted volumes too. The dashboard has it as "Change type or encryption" on Volumes.
- **Images.** Uploading an encrypted volume as an image, or saving a server with an encrypted root as one, makes an encrypted image:
  the LUKS container with the image's own copy of the key. A volume or a server of that image is encrypted with a copy of the key. See
  [Encrypted images](image-storage.md#encrypted-images).
- **Not supported yet** (the API answers 409): rebuild and rescue of a server whose root disk is encrypted, replication of an encrypted
  volume to NFS (to LVM and Ceph it works), and a retype that changes the encryption of an attached volume (a root disk included).
- **Check.** On the storage side the bytes are not readable: `strings` on the LV or the NFS file, or `rbd export`, shows no file system
  content.

## Volume groups

A volume group holds volumes that are snapshotted together. A volume is in one group at most, and only volumes of the
types the group lists can join it (`cloudx volume-group create db --volume-type gp2 --volume-type ceph-rbd --volume a`).
Members may live on different backends and storage nodes. `cloudx volume create c --size 10 --group db` makes a volume
in the group; a retype to a type the group does not list answers 409.

- **Group types** (admin, `cloudx group-type`): `default` and `consistency` come built in. A type with
  `consistent_snapshot` set takes every snapshot of the group at the same moment: the servers using the group's volumes
  are paused, the volumes are snapshotted, and the servers are resumed, also when a snapshot fails. The pause lasts as
  long as the LVM and Ceph snapshots take and the copies of NFS disks in use need to begin (libvirt copies the disks of
  one guest in one job, as they were when it began). A compute node resumes a guest by itself after 120 seconds if
  nobody does. Snapshots of the `default` type are taken volume by volume, without a pause. A multi-attach volume in
  use cannot be in a consistent snapshot (409): not every server writing to it is known.
- **Group snapshots** (`cloudx group-snapshot create db --name nightly`): one ordinary snapshot per volume, named
  `<group snapshot>-<volume>`. They are deleted together (`cloudx group-snapshot delete nightly`); deleting one of them
  alone answers 409. A group snapshot is `available` when all its snapshots are, `error` when one failed.
- **New groups from old ones**: `--from-group-snapshot nightly` restores every snapshot into a new volume of the new
  group, `--from-group db` clones every volume (none may be attached). The new volumes are named `<new group>-<volume>`;
  a name already in use stops the request before anything is made.
- **Deleting**: a group that still has volumes answers 409; `--delete-volumes` deletes them too, but not when one is
  attached or has snapshots, and a group with group snapshots is not deleted. A volume of a group may be deleted on its
  own; it leaves the group.
- **Quota**: 10 groups per project (`groups` in `os-quota-sets`).
- **Consistency groups**: `/consistencygroups` and `/cgsnapshots` still answer, as groups of type `consistency`. They
  are deprecated and go after v2. Since this release a volume is in one group at most, a group holds volumes of its own
  project only, and a consistency group may span storage nodes.

## Image storage

One backend for the whole image service, files by default or MinIO. See [image-storage.md](image-storage.md). Images are not stored in Ceph.

## Object store

Each bucket has a bucket type, and the type names the driver, so the two drivers can run side by side in one cloud:

```bash
cloudx object-store type create local-files --driver filesystem     # files under /var/lib/cloudx/object-store (config key "root")
cloudx object-store type create minio --driver s3 \
  --config '{"endpoint_url": "http://<minio-host>:9000", "access_key": "<key>", "secret_key": "<secret>", "use_ssl": false}'
cloudx object-store type list
cloudx object-store type set minio --default                        # the type of buckets that name none; at first the oldest type
```

With more than one controller the directory of the `filesystem` driver must be the same storage on all of them (a mounted share):
each API writes to its own disk, and an upload is found again only by the controller that took it. See [object-store.md](object-store.md).

The `s3` driver is meant for MinIO, AWS S3 and Ceph Object Gateway. Only the S3 protocol is used. Ceph Object Gateway was not tried, and no run of either driver is recorded for this release.

## File store

NFS shares from NFS-Ganesha and SMB shares from Samba, on thin LVM disks in the volume group of a node or on RBD images in Ceph. The type is chosen for each share network. Shares in Ceph go on on another node when theirs is down. See [file-store.md](file-store.md#types-and-nodes).

## Volume replication

A volume can keep one replica: on the LVM of another storage node, on Ceph, or on NFS. A sync copies the volume to the
replica; a failover makes the replica the volume. The replica is as of the last good sync, not a mirror: what the guest wrote
after it is not there.

```bash
cloudx volume enable-replication data-1 --target-type gp2 --target comp02 --interval 15   # LVM of comp02, every 15 min
cloudx volume enable-replication data-2 --target-type ceph-rbd                            # Ceph: no node
cloudx volume set-replication data-1 --no-interval        # sync by hand from now on (--interval N sets it again)
cloudx volume sync-replication data-1                     # only the chunks that changed
cloudx volume sync-replication data-1 --full              # every chunk
cloudx volume failover data-1                             # detached volumes only
cloudx volume disable-replication data-1                  # removes the replica
```

The dashboard has the same on the Volumes page (Actions: Enable replication, Sync replica, Fail over to replica, Disable
replication) and a Replication section on the volume page. The routes are `POST /volumes/{ref}/enable-replication`
(`{"target_type", "target", "interval"}`), `set-replication` (`{"interval"}`), `sync-replication` (`{"full"}`), `failover`
(`?force=true`) and `disable-replication`; the actions are `block-store:volume:replicate` and `block-store:volume:failover`,
open to project members by default ([policy.md](policy.md)).

- **What goes where.** The source is an LVM or a Ceph volume. The target is a volume type of another backend, or the LVM
  type with `--target NODE`, a node of `block_store_lvm_hosts` that is not the volume's own. A node is named only for an LVM
  target. An LVM replica is the LV `rep-<volume id>` on that node; a Ceph replica the image `rep-<volume id>` in the pool; an
  NFS replica the raw file `rep-<volume id>.raw` in the NFS directory.
- **How a sync works.** The worker takes a snapshot of the source (an LVM snapshot `repsnap-...`, or an RBD snapshot), reads
  it in 4 MiB chunks and compares the sha256 of each with the replica's; only the chunks that differ are sent. Nothing is kept
  between syncs, so a sync that stopped half way is mended by the next. The first sync sends everything; a later one sends
  what changed (on the lab, 8 MiB written into a 1 GiB volume: 8 MiB sent; nothing written: 0). The source is read whole once
  for its hashes; an LVM source is then read only at the chunks that changed, a Ceph source is read through again.
  `last_replication_bytes` says what the last good sync sent. A sync of an attached volume works: the snapshot is what the
  guest had written at that moment, as after a power cut.
- **LVM to the LVM of another node** goes over TCP port 9870 from the source node to the target node's `block-store-worker`
  (protocol 2, HMAC with the internal token). **Each LVM node needs `replication_peers`** in
  `/etc/cloudx/block-store-worker/block-store-worker.conf`, the nodes it accepts and reaches, for example
  `replication_peers = comp01=172.20.0.177,comp02=172.20.0.178`, then a restart of `cloudx-block-store-worker`. Without it the
  receiver accepts only loopback and a sync ends in `error`. An LVM source is synced by the worker of its own node, a Ceph source to
  an LVM replica by the worker of the target node, a Ceph source to NFS by any worker.
- **Safe point.** Before a sync writes into the replica, it keeps a safe point: an LVM snapshot `repgood-<id>` on the target or
  the RBD snapshot `repgood`. A good sync drops it. A sync that fails (`replication_status` `error`, the reason in
  `replication_error`) leaves it, so the replica can go back to the last good sync. An NFS replica has no safe point.
- **Schedule.** `--interval N` (minutes, at least 5) makes block-store start a sync every N minutes; `replication_next_at` says
  when. A sync is not started while one runs. `--no-interval` stops it.
- **Failover.** Only for a detached volume (`available`): an attached one is refused even with `force`, because the guest
  would keep the old disk. The replica must have had a good sync. After a failed sync, `?force=true` first takes the replica
  back to the safe point (`lvconvert --merge` or `rbd snap rollback`) and then promotes it; not possible with an NFS replica.
  The promotion renames the replica to the volume's own name (an existing volume of that name on the target is renamed
  aside to `old-<name>-<time>`, not deleted), converts an NFS raw replica to qcow2, and changes the record: backend, node,
  path and volume type are now the replica's. Replication ends (`failed-over`); enable it again to have a new replica.
- **The old copy stays.** The volume's earlier LV, image or file is not removed; `replication_error` names it. Remove it by hand
  when it is not needed. Its snapshots stay with it and keep it pinned.
- **Delete and disable.** Disabling replication or deleting the volume removes the replica. Both, and a failover, are refused
  (409) while a sync runs; the sync ends with `synced` or `error` within the transfer time (a sync that has not ended a day
  after it started is treated as lost).
- **Refused.** An NFS source (not supported yet), an encrypted volume to NFS (an encrypted replica on LVM or Ceph is the LUKS
  container as it is, and opens with the same key after a failover), a target on the same node or backend, a volume of a group
  whose types do not include the target type, a volume that is not `available` or `in-use`. Groups are not replicated as a whole.
- **Lab (2026-12-11, 5 nodes):** LVM comp01 to LVM comp02 on an attached running server, LVM to Ceph, Ceph to LVM of comp02,
  LVM to NFS, an encrypted LVM volume to Ceph: each synced, failed over, attached to a server; a sync cut by stopping the target
  worker, then a failover with force that gave back the last good sync; the 5 minute schedule; delete and disable.

## Moving a volume to another backend or storage node

```bash
cloudx volume migrate data1 --backend ceph     # or lvm, nfs
cloudx volume migrate-cancel data1              # stop it before its copy is done
cloudx volume migrate data1 --backend lvm --node comp02    # to the LVM of that storage node (admin)
cloudx volume migrate root1 --backend ceph    # a server's root volume, while the server runs
```

- **A volume that is not attached** (`available`) is moved cold between LVM, Ceph and NFS: one `qemu-img convert` reads the old volume and writes the new one, made first under the volume's standard name, so nothing goes through the worker's local disk. Then the record follows (`backend`, `path`, `host`) and the old volume is deleted. The worker on the old LV's node copies from LVM; a volume going to LVM is made on the storage node block-store picks; between Ceph and NFS any worker copies (it needs the Ceph client and the NFS share mounted). A move to NFS makes a qcow2 file as big as the data, at most the volume's size: check the free space of the share. It is refused (409) for the same backend (name a node to move an LVM volume to another node), a multi-attach or replicated volume, a volume with snapshots (the move deletes the old volume they depend on), during a backup, and to NFS when `storage_nfs_driver` is off. A new volume name that is taken already (a copy kept after an earlier failure) fails the move and is left alone; any failure removes the half-made copy and leaves the volume `available` where it was, with the reason in `error_message`. A copy may take up to 120 s per GB before it counts as hung. Before 2026-12-16 the copy went through a temporary file as big as the volume on the worker's disk, NFS was refused, and a move within one backend made a copy under a `vol-mig-*` name.
- **A volume attached to a running server**, its root disk included, is moved online. block-store's worker makes the new volume on the other backend (under the standard name, with the volume type's limits), the compute worker of the server's node mirrors the guest's disk to it with libvirt's `blockCopy` while the guest runs, and when the copy is in sync the job is pivoted and the saved domain definition is pointed at the new volume. Right after the pivot the running guest's throttle is set for the new disk: the volume type's limits on LVM, none in libvirt on Ceph (its limits are on the image). Before 2026-12-06 the guest kept the old disk's throttle until its next start, so a volume moved from Ceph to LVM ran without its limits. Then the record follows (`backend`, `path`, `host`) and the old volume is deleted. The volume is `migrating` meanwhile, still attached, so it cannot be detached, deleted or extended; it is back to `in-use` when done.
- **A root volume** moves the same way: the compute worker mirrors the guest's `sda`, and the server's recorded disk path (used by rebuild and unrescue) follows the new volume. While it is `migrating`, compute-api answers 409 to rebuild, rescue, resize, shelve, migrate and live-migrate of the server, because those replace, stop or move the disk the copy follows (when block-store does not answer, the action goes on). A server whose root is on Ceph afterwards live-migrates without copying a disk.
- **To another storage node (`--node`, admin):** an attached LVM volume, root disks included, is copied to the LVM of that node the same way; an attached Ceph volume can be given the node its new LV goes to. The node must be in `BLOCK_STORE_LVM_HOSTS` and differ from the volume's. It is refused when the node already has an LV of the volume's name (a copy kept after an earlier failure: check that nothing uses it and `lvremove` it). Both nodes export a target of the same name while the copy runs; the compute node closes the session by portal and name. Upgrade `cloudx-compute-worker` on every compute node before using it: an older worker closes an iSCSI session by the volume's name alone and can cut the disk it has just moved to. Lab-tested on 2026-12-04 (LVM to another node, root disks included) and on 2026-12-06 (a Ceph root disk to the LVM of a named node, served over iSCSI).
- **A detached LVM volume to another storage node (`--node`, admin)** is copied cold by the worker of the target node: the source node exports the volume to it over iSCSI (its `iscsi_export`, as for an attach), the target makes the LV under the volume's name, copies it with `dd`, logs out and drops the export. Then the record names the target node and path (`available`), and the source node removes its old LV once it reads that record (it asks block-store for up to a minute; when the record does not change, the old LV is kept and the worker log names it). Any failure before that removes the new LV and leaves the volume `available` where it was, with the reason in `error_message`. The volume is `migrating` meanwhile. A target worker that dies during the copy leaves it `migrating` and a partial LV on the target: once that worker is back, check that the copy is not running, `lvremove` the LV on the target and `os-reset_status` the volume to `available` (the source still has the whole volume). Refused (409): a volume that is not `available`, a multi-attach or replicated volume, one with snapshots (they stay on the old node's LVM), a node that already has an LV of that name. The target node needs `open-iscsi` (`prepare-lvm-node.sh` installs it). Its worker is busy with the copy until it ends, as with the other cold copies. Encrypted volumes move as they are (the bytes are copied; the key does not depend on the node).
- **While a volume is `migrating`** (any of these moves), attach, extend and delete answer 409 until it ends, because the move finishes by deleting one of the two copies. Detach was refused already. An admin keeps `os-force_delete` and `os-reset_status` for a move that is stuck. Before 2026-12-06 attach, extend and delete were let through.
- **Refused with a reason (409):** a multi-attach volume, a volume with replication, a volume with a snapshot that is being made or deleted, the same backend as the source, a server that is not `ACTIVE`, or (for a member) a locked server. LVM, Ceph and NFS take part; a move to NFS is also refused when `storage_nfs_driver` is off.
- **LVM as the target:** the LV is made on the server's own compute node when that node is an LVM storage node (`BLOCK_STORE_LVM_HOSTS`, short names compared), so the disk is local; otherwise on the storage node with the least allocated space, and the compute node reaches it over iSCSI like any LVM volume of another node (`iscsi_export` on that node). Before 2026-12-06 it was always the least allocated node.
- **If it fails** before the pivot (the copy does not catch up with the guest's writes within `VOLUME_MIGRATION_TIMEOUT`, 6 hours by default, the destination fails, the compute node cannot reach the new volume): the job is aborted, the new volume is deleted, the guest stays on the old one and the volume's `error_message` says why. **A failure after the pivot** keeps both volumes and puts the reason in `error_message`: the guest already writes to the new one, but its saved definition may still name the old, so the old volume is not deleted. A failure to delete the old volume afterwards is only a warning in the worker log.
- **Cancelling.** `cloudx volume migrate-cancel VOL` (`os-migrate_volume_cancel`, the volume's project or an admin) stops an online move before the guest is switched: the compute worker of the server's node stops the copy without a pivot, the new volume is deleted, and the volume is `in-use` where it was with `error_message` "online migration cancelled on request". The answer is `202` at once; check `cloudx volume show`. A move that has reached the switch finishes anyway. A cancel sent before the copy starts (block-store's worker still making the new volume) stops it at its start; one that no copy picks up within an hour is dropped. A compute worker restarted during the copy resumes it from its journal and forgets the cancel: send it again. A cold move (a detached volume, to another backend or node, also a stopped server's volume moved by `server migrate --move-volumes`) is cancelled the same way: block-store notes the request on the volume (`migration_cancel_requested_at`, needs `cloudx-manage db sync` for `block_store_0010`), the worker that copies reads it every 5 seconds, stops the copy, removes the half-made new volume, and the volume is `available` where it was with `error_message` "cold migration cancelled on request". A cold copy that is done already finishes. A move to Ceph takes up to about half a minute longer to come back: Ceph keeps the stopped copy's hold on the half-made image until its watch times out, and the image is removed before the volume is `available` again. Lab-tested on 2026-12-16: a 1 GiB volume (plain and encrypted) through LVM, NFS, Ceph, NFS and LVM with the same data at every step, a 10 GiB move to NFS cancelled in 2 s and one to another node in 10 s, moves to Ceph cancelled in about 30 s. A stopped server's volume whose move is cancelled stays on its node and the server reaches it over iSCSI, as when the move is refused. Before 2026-12-16 cold moves could not be cancelled (409).
- **NFS.** A volume of a running server, root disks included, also moves NFS <-> LVM and NFS <-> Ceph (`--backend nfs`); `--node` still names the node of a new LV. The new volume is a qcow2 file on the share, which must be mounted on the compute node: a file the node does not see fails the move before the copy. The copy is full, so the file can grow to the size of the volume; check the free space of the share first. A move is refused when the share already has a file of the volume's name (a copy kept after an earlier failure). A detached volume moves to and from NFS cold (see above). Upgrade block-store and the workers on every node first: an older compute worker does not write the qcow2 format. Lab-tested on 2026-12-07: a root and a data volume through LVM, NFS, Ceph, NFS and LVM on a running guest.
- **Encrypted volumes** move in the same ways (data volumes; there are no encrypted root disks), with the same key. The new volume is a LUKS container in which the guest sees exactly as many bytes as before; a container on LVM that comes from Ceph or NFS therefore gets an LV a few MiB bigger than the volume's size. An encrypted disk is never copied to a volume that is not. A detached encrypted volume moves cold the same way: `qemu-img` opens the old and the new volume through their LUKS layer with the volume's key, so a LUKS container on LVM or Ceph becomes an encrypted qcow2 on NFS and back. The storage nodes need `cryptsetup` (`cryptsetup-bin`). Upgrade every compute worker first: a move from a node with an older one fails after two minutes and the volume stays where it was. Lab-tested on 2026-12-07 between LVM, Ceph and NFS on a running guest.
- **Snapshots** stay on the storage the volume leaves, and so does the old volume on LVM or Ceph, because they depend on it: it is renamed to `old-<id>-<suffix>` (so the volume can move back) and deleted with the last of its snapshots. Until then it takes the space it took. A snapshot from before the move is restored to a new volume on that storage; `revert` to it is refused, and no snapshot of a volume is deleted while the volume moves. NFS snapshots are files of their own (those made by CloudX 1.0.24 or older are not usable), so the old NFS file is deleted at once. Needs `cloudx-manage db sync` (`block_store_0006`). The cold move of a detached volume with snapshots is refused: it deletes the old volume, and an LV's snapshots with it. Lab-tested on 2026-12-07 through LVM, Ceph, LVM on both nodes, NFS and Ceph.
- **Not covered:** multi-attach volumes and a stopped server. The API refuses each of these with a 409 before anything starts (lab-tested for all of them).
- **The copy runs beside the compute worker's other work**, so a long one does not hold up other messages to the node. A server that is deleted (or cold-migrated) during the copy loses its guest first, the copy fails, and the worker waits for the volume to leave `migrating` before it releases the volumes.
- **A compute worker that dies during the copy** finishes it when it starts again, from a journal in `/var/lib/cloudx/compute/volume-migrations/`. A copy that had not reached the switch is cancelled and runs from the start. One that had is reported as done without copying; when the worker cannot see the guest on the new volume (it is shut off, for example), both volumes are kept and `error_message` says so. It resumes only for a server compute-api still places on this node: one that was evacuated or deleted meanwhile keeps its record, and if the copy may already have switched, both volumes are left for an operator (the worker log names them). When compute-api does not answer at start, nothing is resumed until the worker is restarted. These points changed after the 2026-12-01 lab run and are covered by unit tests only.
- **No snapshot while it moves:** a snapshot (also a server snapshot, an upload to an image or a group snapshot) of a `migrating` volume is refused with 409, because the old volume is deleted at the end and an LVM snapshot would go with it.
- **A node that never comes back** leaves the volume `migrating`, and the half-made volume on the other backend (named `vol-<id>`) stays. Once the guest is known to use the old volume, `os-reset_status` puts the volume back to `in-use` and the half-made one is removed by hand (`rbd rm` or `lvremove`): a new migration refuses to start while that name exists.
- The conductor now accepts the `backend` field. It dropped it before, so a migration that finished never recorded its new backend; the online path depends on it.
- **Seen on the lab (libvirt 10, QEMU 8.2):** blockCopy of a persistent guest needs the transient-job flag, and a fresh iSCSI device that is still `root:disk` is refused by libvirt's DAC driver ("Setting different DAC user or group ... already in use"), so the worker hands the device to the guest's user first. The cause inside libvirt is not known. With a guest that writes all the time the copy took 218 s instead of about 13 s, and every block the guest wrote during the copy was on the new volume afterwards.

## Volume backups

Backups of volumes (and of database instances) are uploaded to a bucket named `cloudx-backups` on a MinIO that you run. For LVM volumes the worker exports with `qemu-img`, for Ceph volumes with `rbd export`, both from a snapshot that is removed again, so a backup of a volume in use holds one moment. While a backup is being made the volume cannot be deleted or migrated (409). For an NFS volume it uploads a qcow2 copy that holds one moment (made by libvirt while the guest runs, so the share needs room for it), and restores it to NFS. A backup of a volume that is migrating, or of a multi-attach NFS volume in use, is refused (409). CloudX does not install MinIO. See [snapshot.md](snapshot.md) and [production-readiness.md](production-readiness.md). Backups of the PostgreSQL database are not provided.
