# Drain limits: target choice, free space, offline volume moves

Date: 2026-12-05 (overnight run). Status: part 1 implemented on branch feat/drain-capacity-target; part 2 detached
volumes implemented on branch feat/offline-volume-move (2026-12-06, same night); part 2 stopped servers approved 2026-12-06, branch feat/stopped-server-volume-move. Decisions in this document are Claude's, under the overnight rules Sandy set on 2026-12-05 (design
calls allowed; large or risky work stops at the design).

## Why

`cloudx host drain NODE --move-volumes --target OTHER` (PR #186) copies the local LVM volumes of running servers to
OTHER and live-migrates the servers there. Three limits were left:

1. The operator must name the target.
2. Nothing checks that the volumes fit on the target: a full volume group fails a copy halfway through the drain.
3. Detached volumes and the volumes of stopped servers are never moved; the drain lists them and the node is not empty.

## Part 1 (built): target choice and free space

**Free space per storage node.** block-store gets `GET /scheduler-stats/get_pools` (admin only, as in Cinder; inline
role check, not a new policy action). For every node in `BLOCK_STORE_LVM_HOSTS` it calls the node's worker (RPC
`pool_stats`, 10 s timeout), which answers with the size and the free space of its volume group (`vgs vg_size,vg_free`).
Each pool is `{"name": "<host>@lvm#lvm", "capabilities": {"host", "volume_backend_name": "lvm", "total_capacity_gb",
"free_capacity_gb", "allocated_capacity_gb"}}`; `allocated_capacity_gb` is the sum of the sizes block-store placed on
the node. A node that does not answer is listed with `error` and null capacity, so one dead node does not hide the rest.

*Why the volume group's free space, not the thin pool's:* a node move creates a thick LV of the full size
(`lvm.create` default), so `vg_free` is what the copy needs. Thin volumes created later draw on the pool, which is
already carved out of the VG.

**Target choice.** Without `--target`, the drain picks, before it disables anything: among the compute nodes that are
enabled and not forced down (`GET /os-services`), the LVM storage nodes other than the drained one whose free space is
known, the one with the most free space. Host names are compared by their short name. It prints its pick. No candidate,
or no answer about free space: nothing changes, exit 1, and the message asks for `--target`.

A `--target` that block-store does not list as an LVM node is refused before anything changes. When block-store does not
answer for a given `--target`, the drain warns and copies without the check (the old behaviour), because the operator
named the node.

**Fitting.** The free space is read once. The plan is walked in order (after the segment check, so skipped servers do
not use space); a server whose volumes no longer fit in what is left is skipped, with the sizes in the reason. The dry run
shows the same. Volumes others create on the target meanwhile are not counted; that race ends in a failed copy, which the
drain already handles.

*Not done:* the target's CPU/RAM placement capacity. Live migration already refuses a target without room, after the
copy; checking placement up front would need the placement candidates per server and is left out.

## Part 2 (design only): offline volume moves

### Detached volumes (built on feat/offline-volume-move)

As built: as below, plus the source node removes its old LV only after it reads block-store's record naming the new node
and path (up to 12 reads, 5 s apart), because the record is updated by a conductor cast that can arrive later; otherwise
it keeps the LV and logs it. Encrypted volumes are allowed (the bytes are copied as they are). The initiator code moved to
`shared/iscsi_initiator.py` so compute-worker and block-store-worker share it. The drain copies detached LVM volumes
after the servers, counted against the target's free space.

`os-migrate_volume` with `node` answered 400 for a volume that is not attached to a running server. Proposed:

- API: an `available` LVM volume (not encrypted, no snapshots, no replication) may take `node` (admin). block-store sets
  it `migrating` and casts `migrate_volume_to_node` to the **target** node's worker with the source host.
- Target worker: refuse if an LV of that name exists (as the online path does); create the LV; ask the source worker by
  RPC to export the volume to this node's initiator (`export_volume`, existing), log in with `iscsiadm`, copy with
  `qemu-img convert -O raw` (skips zeroes) or `dd`, log out, `unexport_volume`; tell the conductor the new host and path,
  status `available`; then cast the source worker to delete its LV. Any failure: delete the new LV, record back to the
  source, status `available` with `error_message`.
- Pull from the target, not push from the source: the target owns the LV it creates and cleans it up on failure.
- Needs `open-iscsi` on storage nodes that are not compute nodes (a package dependency of block-store-worker).

### Volumes of stopped servers (approved by Sandy 2026-12-06, branch feat/stopped-server-volume-move)

A stopped server's libvirt definition holds its disk paths and `start` uses it, so its volumes are not moved behind its
back: they move with a cold migration. What exists already: `migrate` of a `SHUTOFF` server has the source worker drop the
domain and release the volumes (`available`), then cast the build to the target; the build re-reads the root volume and
goes back on the queue while it is not `available` (deadline `ROOT_VOLUME_WAIT_TIMEOUT`, 1 h). Data volumes are read
once, without waiting.

- **API.** `POST /servers/{id}/migrate {"host": T, "move_volumes": true}`: admin (the migrate policy), `SHUTOFF` only (409
  otherwise), `host` required (400). The volumes considered are the server's LVM volumes (root and attached) on the
  server's node (short names compared). Before anything changes, compute-api asks block-store about each one
  (`POST /internal/volumes/{id}/move-to-node` with `dry_run`); the response lists `moving_volumes` and `staying_volumes`
  (id and reason). A block-store that does not answer gives 503 and nothing changes. Then the migration runs as today
  with the server `MIGRATING` throughout.
- **block-store.** The internal route runs the checks of the detached move (LVM to LVM, another node in
  `BLOCK_STORE_LVM_HOSTS`, not multi-attach, no replication, no snapshots) and accepts a volume that is `available` or
  `in-use` by the named `server_id`. Without `dry_run` it needs `available`, sets `migrating` and casts
  `move_volume_to_node` to T, as the admin route does.
- **Source worker (`relocate_out`).** After the volumes are released it asks block-store to move each listed volume to
  T; a refusal or error is logged and that volume stays. Then it casts the build, as before: it does not wait.
- **Build on T.** Waits (back on the queue) while the root volume or any data volume is `migrating`, then maps each
  volume from its record, so a moved one is a local LV and one that stayed is reached over iSCSI. The deadline grows
  with the volumes moved: `max(1 h, 120 s per GB + 10 min)`, set by compute-api.
- **A failed copy** leaves that volume `available` on the source with the reason in `error_message`; the server is still
  built on T and comes back `SHUTOFF`.
- **CLI.** `cloudx server migrate SERVER [--host T] [--move-volumes]` (no cold-migrate command existed).
- **Drain.** With `--move-volumes`, a `SHUTOFF` server of the node is cold-migrated to the target with `move_volumes`;
  its movable volumes count against the target's free space (one that does not fit skips the server, as for running
  ones), the wait allows for the copies, and the volumes still on the node are listed at the end.
- **Upgrade.** compute-worker on the target must be the new one: an older build does not wait for data volumes.
- **Not covered:** a stopped server on another node that uses a volume of the drained node (listed, as before);
  attaching a released volume elsewhere in the instant between the release and the move request.

## Tests (part 1)

- Worker: `vgs` output parsed; `pool_stats` names the node.
- API: every LVM node listed with capacity and allocation; a node without an answer has `error`; a member gets 403.
- CLI: auto target = enabled, not forced down, LVM, not the drained node, most free; unknown free space never picked;
  no candidate or no answer changes nothing and asks for `--target`; a non-LVM `--target` is refused before the disable;
  volumes that do not fit hold their server back with the sizes; the dry run shows it; a given `--target` without an
  answer still moves with a warning; short and full host names match.
