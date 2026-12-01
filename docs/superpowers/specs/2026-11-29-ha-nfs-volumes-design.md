# Instance HA for servers with NFS volumes (design)

Status: approved 2026-11-29; phase 0 and phase 1 built and run on the lab (results in `docs/ha.md`, "Servers on NFS"). Phase 2 (fence at the NFS server) built and run on the lab 2026-11-30 (branch feat/ha-nfs-fence; results in `docs/ha.md`, "Fence at the NFS server").

## Intent

`cloudx ha protect` refuses a server whose volumes are on the NFS backend of block-store, because an NFS volume has no
`host` (`service.py`: `host = None  # storage node (LVM only)`), so the server's volumes "could not be located". Ceph and
LVM servers can be protected; NFS ones cannot. Goal: a server whose volumes are qcow2 files on the shared NFS directory
can be protected and evacuated, without ever letting an evacuated copy and the old guest write to the same file.

Sandy picked "instance HA for servers with NFS block-store volumes" (not HA of the file store, which is one share on one
node, and not servers that mount a share from inside the guest, which already works).

Non-goals: HA of the file store (Ganesha) itself; managing the NFS server or its exports from CloudX; NFS for images or
object storage; changes to ha-watchdog.

Anti-goal: an evacuated guest and the old guest writing to the same qcow2. If phase 1 cannot guarantee that in some
failure, the documentation says so in plain words instead of claiming protection.

## What the code showed

- `drivers/nfs.py`: a volume is `{STORAGE_NFS_DIR}/{name}.qcow2`. Storage node and every compute node mount the same
  export; libvirt attaches the file as a `type="file"` disk (`libvirt_driver.py`).
- CloudX does not set up or manage the NFS server. The legacy install guide puts `nfs-kernel-server` on the storage
  node, next to `block-store-worker`. Nothing in the code edits exports.
- `docs/storage-backends.md` says NFS volumes "have not been run on this release; do not create a volume type with
  `--backend nfs`". The lab has no NFS server. The backend itself must be proven before HA can be.
- The existing fences do not fit: `POST /internal/fence` revokes an iSCSI ACL (needs the volume's host and the node's
  iqn) or blocklists Ceph watchers. For an NFS volume there is nothing to revoke.
- Candidate natural guard: qemu locks a qcow2 for write (OFD locks); on NFSv4 the lock lives on the server for the
  client's lease (about 90 s for knfsd). Not yet seen on the lab.

## Approaches

- A: no active fence. NFS volumes count as shared storage; the fence step reports that it has nothing to cut; the
  qemu image lock and the watchdog are the guards.
  - Node dead: the lock is freed when the lease expires; the evacuation has to retry until then.
  - Node alive but cut off from ha-api only: the lock is still held, the new guest cannot start, the recovery is
    `failed`, nothing is corrupted.
  - Hole: a node cut off from the NFS server as well. The lease expires, the lock is gone, and the old guest can write
    after it reconnects. Only the watchdog covers it.
- B: fence at the NFS server. A worker on the NFS server cuts the dead node's client off (`exportfs -u` or knfsd
  client expire) before the evacuation. A real guarantee, but it cuts every guest of that node off and works only when
  the NFS server is the CloudX storage node, not an outside NAS.
- C (chosen): A first, built on evidence from the lab; B only if the lab shows A's holes matter in practice.

## Design

### Phase 0: prove the backend and measure (lab, on instruction)

Put `nfs-kernel-server` on one lab node, mount it on both compute nodes, add a volume type `--backend nfs`, and run the
ordinary lifecycle: create, boot from it, attach and detach a data volume, snapshot, extend, delete. Fix what breaks as
separate commits (each with a test). Then measure, without any CloudX change:

1. With a guest running on `comp01`, does a second `qemu` on `comp02` refuse to open the same qcow2
   (`Failed to get "write" lock`)?
2. With `comp01` powered off, how long until `comp02` can open it (the lease)?
3. With `comp01` alive but cut off from the NFS server for longer than the lease: what does the old guest do when the
   link returns, and can the new guest open the file meanwhile?

These three results fix the retry window of phase 1 and show how big the hole is.

### Phase 1: protect and evacuate (A)

1. **NFS volumes count as shared storage.** `shared.ha_logic` gets `SHARED_NFS = "(nfs)"`, next to `SHARED_CEPH`; the
   HA volume listing reports it for a volume with `backend` `nfs` and no host. `partition` and `protect` accept it (an
   LVM volume of the server's own node, or of unknown host, is still refused). Mixed servers (NFS with Ceph or LVM)
   work as the Ceph ones do.
2. **Fence result.** `POST /internal/fence` answers `no-fence` for an NFS volume: nothing was cut, the volume is
   guarded by the image lock. It does not block the evacuation. The recovery message says `no NFS fence for VOLUME;
   only the image lock and the watchdog stop an old guest`, in the style of the Ceph `no-watcher` note.
3. **Iscsi iqn only for LVM.** A server whose volumes are all NFS, or NFS and Ceph, needs no `initiator_iqn` (the same
   rule as Ceph).
4. **Retry until the lock is free (changed after phase 0).** The first idea, ha-api evacuating again while the server ends
   `ERROR`, does not work: the first evacuation already moves the server to the new host, and a second `evacuate` from a
   host that is not forced down is refused. The retry is in the compute-worker of the new node: `define_and_start` calls
   `domain.create()` again every 5 s while libvirt says `Is another process using the image`, for
   `COMPUTE_START_LOCK_WAIT` seconds (default 150; the lock was free 63 to 94 s after a power-off). ha-api waits 300 s
   for `ACTIVE`. When the old node is alive and only cut off from ha-api, its own worker destroys the stale domain once
   the API shows the server on another host, which frees the lock; the retry bridges that gap (31 s in the lab).
5. **Docs.** `docs/ha.md` gains "Servers on NFS" with the three guards, the hole and the lab results;
   `docs/storage-backends.md` says what was run; `CHANGELOG.md`.

### Phase 2: fence at the NFS server (deferred 2026-11-30, by decision of Sandy)

Not built. Lab evidence after phase 1 (see `docs/ha.md`, "Servers on NFS"): a node cut off from the NFS server loses its
lock after about 90 s, but its old guest's disk I/O froze and did not resume after the link returned (writer on the root
disk, write counter and file mtime watched 130 to 160 s, also with ha-api cut and a second guest on the file). With
`ha-watchdog` on, `virsh destroy` cannot kill a qemu stuck on a hard NFS mount until the link returns, but the stuck
process cannot write either. So the hole exists in principle (the lock is gone) but was not seen to write. Reasons to
build it anyway: a guarantee instead of an observation, and a faster evacuation (no 90 s lease wait).

If it is taken up, two options were put to Sandy:
- A: a worker on the NFS server (it must be a CloudX storage node running block-store-worker) runs `exportfs -u
  NODE_IP:/export`, so the old node has no access at all; the lock is released at once. Needs the export path and the
  node's address (the heartbeat knows the initiator iqn, not the address), and an operator step to re-export after the node
  is returned to `up` (`ha reset`). Cuts every guest of that node.
- B: only expire the NFS client's state (`/proc/fs/nfsd/clients/*/ctl`, kernel 5.3+): faster evacuation, no extra
  guarantee against the old guest.
Either needs its own design, a worker RPC like `fence_volume` for Ceph, and a lab run. It does not apply when the NFS server
is an outside NAS. Recommendation at the time: do not build until a lab or production run shows an old guest writing.

#### Phase 2, revised proposal (2026-11-30, not yet approved)

Sandy's answer to the deferred phase: if it is built, write a plan first. Reading the code for that plan changed the
mechanism of option A:

- `exportfs -u NODE_IP:/export` cannot remove one node from a subnet export. The lab exports `172.20.0.0/24` in one entry
  (`nfs-lab-setup.sh`), and the legacy guide does the same; it works only if every node has its own export line.
- Expiring the client's state alone (option B) releases the image lock of a node that is alive and writing, which is the
  opposite of the anti-goal. The lock may only be released after the node can no longer reach the server.
- ha-api does not know a node's address: the heartbeat carries only `initiator_iqn`.

Proposed mechanism (A2), on the block-store-worker of the NFS server, in this order: (1) put the node's IPv4 address in an
nftables set that drops `tcp dport 2049` from it (table `inet cloudx_ha_fence`; idempotent); (2) write `expire` to
`/proc/fs/nfsd/clients/<id>/ctl` of every client whose `info` shows that address, which frees its locks at once. A node that
is alive keeps its mount but every request stalls, as on a hard NFS mount with the link down; it cannot take the lock back.
`cloudx ha reset HOST` removes the address from the set. Settings: `STORAGE_NFS_FENCE=true` on the NFS server's worker,
`STORAGE_NFS_FENCE_HOST=<its block-store host>` on block-store, `COMPUTE_NFS_ADDRESS` on a compute node (default: the local
address used to reach ha-api). Unset: phase 1 behaviour, unchanged. Fail closed: a fence error means no evacuation; a reset
whose unfence fails leaves the host `fenced`.

Open risk that the lab must answer first (plan, task 0): after the unfence the old qemu may complete the writes that were
queued while the link was cut. Phase 1 saw a frozen guest that did not resume, but that was with the lock gone, not with a
new guest holding it. If it does write, `ha reset` has to wait until the old node's guests are destroyed, and the design
changes accordingly.

## Tests

Unit tests first: `partition` and `protect` with the NFS marker (accepted; LVM on the same host refused; mixed server);
`server_volume_hosts` for an NFS volume; the fence endpoint with an NFS volume (`no-fence`, no worker call, no iqn
needed); `recover` for an all-NFS server without iqn (evacuates, message), for and, in compute-worker, a lock error that clears, one that lasts the whole window, and another error that is not retried.
Lab, only on instruction: phase 0 (NFS server setup, lifecycle, three measurements), then a protected NFS server on a
cut-off node and on a powered-off node.

## Left to the builder

The exact retry interval and setting name, how `recover` recognises a lock error versus any other `ERROR`, the wording
of messages, and the NFS server layout on the lab.
