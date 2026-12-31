# Snapshot & Backup

CloudX supports two forms of data protection: **Volume Snapshot** (COW on the storage backend) and **Volume Backup** (a full export to MinIO/S3 object storage).

## Volume Snapshot (Backend-Level)

Volume snapshots are handled natively by the storage backend:
- **LVM backend**: LVM COW (copy-on-write) snapshot at `/dev/VG/snap-xxx`.
- **Ceph backend**: Ceph RBD snapshot at `rbd:pool/image@snap-xxx`.
- **NFS backend**: a copy of the volume in a qcow2 file of its own, so it takes as much space as the volume has data. While a server
  that uses the volume runs, libvirt on its compute node makes the copy, as the disk was when the copy began; until it ends the server
  cannot be live-migrated and stopping it puts the snapshot in `error`. While the copy of an unused volume runs, a server that needs it
  cannot start. A multi-attach volume is snapshotted only while it is detached. Upgrade the compute workers before block-store's.

Snapshots of unencrypted NFS volumes made by CloudX 1.0.24 or older are **not** usable: they changed with every later write to the volume.
Take new ones and delete them.

```bash
cloudx snapshot list
cloudx volume snapshot vol1 --name snap1
cloudx volume create vol2 --size 10 --snapshot snap1
```

### Snapshot schedules

A schedule takes a snapshot of a volume at an interval and keeps the newest ones it took. It is set through the API, one per volume:

```bash
curl -X POST -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"interval_seconds": 86400, "retention_count": 7}' "$BLOCK_STORE_URL/volumes/<volume>/schedules"
```

`GET` on the same path shows it, `DELETE $BLOCK_STORE_URL/schedules/<id>` ends it and keeps the snapshots it took. Once there are more
than `retention_count` usable ones the oldest are deleted from the storage; snapshots you took yourself are never touched. A run is
skipped while the previous snapshot is still being made or the volume is migrating.

Up to CloudX 1.0.24 a schedule wrote a record and took **no** snapshot. `cloudx-manage db sync` (needed after the upgrade) puts those records in `error`; delete them.

## Volume Backup (MinIO Object Storage)

CloudX backs up block storage volumes:
- It exports the full volume (`qemu-img` / `rbd export`) and uploads the file (raw; qcow2 for an NFS volume) to the MinIO bucket `cloudx-backups`.
- It survives even a total failure of the physical storage node.

CloudX does not install the object store. Run MinIO (or use another S3 store) and tell every storage node where it is, in
`/etc/cloudx/block-store-worker/block-store-worker.conf` (mode 640, `root:cloudx`), then restart `cloudx-block-store-worker`:

```ini
[DEFAULT]
minio_endpoint = http://10.0.0.5:9000
minio_access_key = <key>
minio_secret_key = <secret>
# backup_bucket = cloudx-backups     # made at the first backup when the key may do that
```

Before 2.0 this also needed the program `mc` on the storage node. It is not used any more.

```bash
cloudx volume backup vol1 --name backup-20260831
cloudx backup list
cloudx backup restore <backup_id>    # restore into a new volume
```

A restored volume counts in the quota like any new volume, and its name must be free in the project (`restore-<backup>` without a name). A backup cannot be deleted while a volume is being made from it (`409` names the volume); deleting that volume ends the wait.

## Server Snapshot

```bash
cloudx server snapshot vm1 --name snap-vm1
cloudx image show snap-vm1
```

Server snapshot flow:

```text
VM -> Root Volume Snapshot -> block-store-worker (qemu-img, qcow2) -> Image API (Image)
```

The command returns at once with the volume snapshot (`creating`) and the name of the image to come. The block-store-worker
of the node that holds the root volume exports the snapshot, converts it to qcow2 and uploads it to image-api as a private
image of the server's project, then removes the volume snapshot it made. Read the progress with `cloudx image list`: the
image shows up as `ACTIVE` when the upload ends. A name that an image of the server's project already has is refused
with 409 before anything is snapshotted (image names are unique per project). If the export or the upload fails, no image appears and the volume snapshot stays in `error` with the reason
(`cloudx snapshot list`); delete it with `cloudx snapshot delete`.

The server keeps running while this happens. On LVM the snapshot has a copy-on-write area of 20% of the volume, so a guest
that writes more than that while the export runs invalidates the snapshot and the upload fails; run it again.

The resulting snapshot image can be reused to create new VMs.
