# Cancelling an online volume migration

Date: 2026-12-06. Status: item 2 of the online-migration gaps Sandy ordered on 2026-12-06; design waiting for approval.

## Why

An online move (`cloudx volume migrate VOL --backend` or `--node` on an attached volume) can run for hours on a large
volume, up to `VOLUME_MIGRATION_TIMEOUT` (6 h). Today it can only be waited out. Users and admins (a drain that took
the wrong node) need to stop it and keep the volume where it was.

## Approaches

1. **A flag the copy loop reads** (chosen): compute-worker keeps a set of cancelled volume ids; `block_copy`'s poll loop
   checks it and stops before the pivot, which is the failure path that exists (abort the job without a pivot, drop the
   session, the block-store worker deletes the new volume, the record goes back to `in-use`).
2. `virsh blockjob --abort` from the API side through a new worker call that touches the domain directly: races with
   the copy thread's own abort and pivot, and bypasses the journal.
3. Delete the new volume to make the copy fail: data-plane errors instead of a clean stop, and slow to notice.

## Design

- **API:** `POST /volumes/{ref}/action {"os-migrate_volume_cancel": {}}`, allowed to whoever may act on the volume
  (its project, or an admin). Only a `migrating` volume attached to a server (the online path) can be cancelled;
  anything else answers 409 (cold moves of detached or stopped-server volumes: not covered here). The answer is `202`
  with `{"cancel": "requested"}`: the cast goes to the compute worker of the server's node.
- **compute-worker:** `cancel_volume_migration {volume_id}` adds the id to a cancel set with a timestamp (entries older
  than an hour are dropped, so a late message cannot stop a later move of the same volume). `block_copy` gets a
  `should_stop` callable; the poll loop raises `MigrationCancelled` while the job is not in sync or right before
  `on_pivot`. A copy whose thread has not started yet stops at its start. Once `on_pivot` has run the cancel is too late
  and is only logged; the move completes.
- **block-store worker:** `abort_online_migration` with `cancelled: true` deletes the new volume as now and writes
  `error_message = "online migration cancelled on request"` instead of "online migration failed: ...".
- **CLI:** `cloudx volume migrate-cancel VOL`. The dashboard has no volume migration, so nothing there.
- A worker restarted mid-copy resumes from its journal and forgets the cancel; cancelling again works. Documented.

## Tests

Unit: API refusals (not migrating, not attached, cold move), the cast and its routing; the copy loop stops before the
pivot and never after `on_pivot`; a cancel that arrives before the copy starts; the expiry of old entries; the
block-store message. Lab: a large root and a data volume moved LVM -> Ceph while the guest writes, cancelled during
the copy: the guest stays on the old volume with its data, the new volume is gone, the record is `in-use` with the
message; a cancel after the move ended does nothing.
