# Image storage

The image service keeps image files in one place for the whole cloud, chosen by `image_storage_backend` in `/etc/cloudx/image-api/image-api.conf`: local files (the default) or MinIO. Images are not stored in Ceph. Volume backups also use a MinIO bucket, see [storage-backends.md](storage-backends.md) and [snapshot.md](snapshot.md).

## File Backend

```env
IMAGE_STORAGE_BACKEND=file
IMAGE_STORE_PATH=/var/lib/cloudx/images
```

This is the default. Image files are written to the directory set by `image_store_path` (`/var/lib/cloudx/images`) on the node that runs `image-api` and `image-worker`. PostgreSQL stores metadata including:

- `storage_backend=file`
- `object_name`
- `filename`
- `size`
- `checksum`

## MinIO Backend

```env
IMAGE_STORAGE_BACKEND=minio
MINIO_ENDPOINT=http://minio:9000
MINIO_ACCESS_KEY=minioadmin
MINIO_SECRET_KEY=minioadmin
MINIO_BUCKET=cloudx-images
MINIO_SECURE=false
```

CloudX does not install MinIO. Run it yourself (the MinIO binary or package, as a service on the storage node or elsewhere), create the `cloudx-images` bucket, and put the settings above in `/etc/cloudx/image-api/image-api.conf` as lowercase keys (`image_storage_backend = minio`, `minio_endpoint = http://<minio-host>:9000`, and so on). Then restart `cloudx-image-api` and `cloudx-image-worker`. The API still computes SHA256 checksum and size before storing metadata in PostgreSQL.

## API Compatibility

The CLI remains unchanged:

```bash
image upload ubuntu --file ./ubuntu.qcow2 --disk-format qcow2
image show ubuntu
```

`image show` includes `storage_backend` and `object_name` so callers can see where bytes are stored.

## Convert to raw at upload

A server booted from a Ceph or LVM volume has the image converted to raw every time (`qemu-img convert -O raw`). To do that once, at upload:

```bash
cloudx image upload ubuntu --file ./ubuntu.qcow2 --convert-to raw
```

The API form field is `convert_to=raw` on `POST /images` and on `POST /images/import-path`. After the file is saved and checked, `qemu-img convert -f <disk_format> -O raw` writes a raw file in `IMAGE_CONVERT_DIR` on the image-api node's own disk (default `/var/lib/cloudx/image-convert`; plan room for the raw file there), and a copy of it written byte by byte replaces the stored one. Since 1.0.27: before, qemu-img wrote into the store, and on a CephFS store the data next to the holes of the raw file read back as zeros once the page cache was dropped. The image then has `disk_format=raw`, and its `size`, `checksum`, `os_hash_value` and `virtual_size` are those of the raw file (the raw file is sparse where the guest has holes, but it is as large as the virtual size when it is copied, so plan the space). An image that is already raw is kept as it is. With `import-path` the file the operator named is never changed: the copy in the store is converted.

Limits: only `raw` is a valid target (400 otherwise); the file backend only (400 with MinIO, where the image is not inspected); a failed conversion is a 502 and the upload is removed, as for any failed upload. The CLI waits up to an hour for the answer when `--convert-to` is given, because the server converts before it answers. Not done: converting in the background, other target formats, a conversion option in the dashboard, and converting an image that is already stored.

## What an image file may be

An image must be one whole file. A file that takes its data from another one is refused, at upload (`400`), at import, and again on
the node that makes a volume or a server disk from it: a qcow2 with a backing file or an external data file, and a VMDK that names
its extents (`monolithicFlat`, `twoGbMaxExtent...`; `monolithicSparse` and `streamOptimized` are fine). Make one file of it first:
`qemu-img convert -O qcow2 disk.vmdk disk.qcow2`.

## Importing from a URL

`POST /v2/tasks` downloads an image from an `http` or `https` URL. image-worker only contacts public addresses, checks every
redirect the same way (at most 5), and gives a download 6 hours. To import from a mirror inside your network, list its network in
`outbound_allowed_networks` in `cloudx.conf` on the node of image-worker and restart it. The reason for a failure is in the
`message` of the task.
