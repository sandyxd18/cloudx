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

## Converting images

A server booted from a Ceph or LVM volume has the image converted to raw every time (`qemu-img convert -O raw`). Converting the image once, in the store, spares every boot that work. An image converts to `raw`, `qcow2`, `vmdk`, `vdi` or `vhd`, at upload or later:

```bash
cloudx image upload ubuntu --file ./ubuntu.qcow2 --convert-to raw   # convert after the upload
cloudx image convert ubuntu --disk-format qcow2                     # convert an image that is stored
cloudx image show ubuntu                                            # status: converting, then active
```

The API is the form field `convert_to` on `POST /images` and the field of the same name on `POST /images/import-path`, and `POST /images/{ref}/convert {"disk_format": "raw"}` for a stored image (its owner, an admin of the owner's domain, or an admin; policy action `image:image:convert`). In the dashboard it is "Convert after upload" on the upload form and "Convert disk format" in the actions of Images.

The conversion runs in the background, on the file backend and on MinIO:

1. image-api keeps the upload as it is, sets the image to `converting` and casts `convert_image` to image-worker. The upload answers `201` (the convert route `202`) at once.
2. image-worker reads the format qemu-img finds in the file (not the one the record names) and writes the new format to a new object of the image, `<image id>-<random>.<format>`. qemu-img always writes into `IMAGE_CONVERT_DIR` on the worker's own disk (default `/var/lib/cloudx/image-convert`; plan room for the converted image, and for the image itself with MinIO, which is downloaded there first). The result is then copied into the file store with plain writes, or uploaded to MinIO. qemu-img leaves holes in what it writes (the zeros of a raw file, parts of a vhd), and on a CephFS store the data next to those holes read back as zeros once the page cache was dropped; a plain copy has no holes.
3. image-api takes the new object: the image gets the new `disk_format`, `size`, `checksum`, `os_hash_value` and `virtual_size`, its signature is cleared (the signed bytes are gone), the old object is removed, and the status is `active` again.

Until the end the image keeps serving its old file, so a server or volume made from it meanwhile gets the old format whole. A raw file is as large as the virtual size when it is copied (sparse where the guest has holes), so plan the space.

When the conversion fails the image is `active` in its old format and the reason is in the property `conversion_error`. When image-worker cannot be reached at upload the image is `active` with that reason; the convert route answers `503`. A conversion that has not ended after `IMAGE_CONVERT_MAX_HOURS` (default 6, the reconciler of image-worker checks every minute) is ended the same way, so an image does not stay `converting` when its worker stopped.

Refused: a format outside the five (`400`); an image that is `converting` already, not `active`, `protected`, already in that format, or encrypted (`409`); deleting an image while it converts (`409`, delete it once that has ended). An image that takes its data from another file (a qcow2 backing file or data file) is not converted. With `import-path` the file the operator named is never changed: the copy in the store is converted.

## Encrypted images

An encrypted volume, or a server whose root disk is encrypted, can be saved as an image (`cloudx volume upload-image VOL --name IMG`, `cloudx server snapshot SERVER --name IMG`, or `POST /volumes/{ref}/upload-image` and `POST /servers/{ref}/snapshots`). The image holds the LUKS container of the disk, raw, and has its own copy of the key: key-manager copies the passphrase into a new key of the image's project, and the image records its id in the property `cinder_encryption_key_id` (with `cinder_encryption_key_deletion_policy: on_image_deletion`, as Cinder sets on a Glance image). On LVM and Ceph the container is uploaded as it is on the disk; an NFS volume is a qcow2 with a LUKS layer, and qemu-img writes what the guest sees into a new LUKS container under the same key. No passphrase leaves key-manager except into the 0600 tmpfs file qemu-img reads.

A volume or a server made from an encrypted image is encrypted with a copy of the image's key, whatever the volume type or `encrypted_root` says. On LVM and Ceph the container is copied byte for byte, never decrypted; on NFS qemu-img writes it into an encrypted qcow2 under the same key. The image must fit the volume: what the guest sees of the container may not be bigger than the volume's size. A bigger volume leaves the rest of the device to the container, as an extended volume does.

Deleting the volume the image came from leaves the image usable, since it has its own key. Deleting the image deletes its key. Its download is the LUKS container, unreadable without the key, and it cannot be converted (`409`). Only image-api sets the key properties: an upload that names a key is for services only (`403` for users), and `PATCH` refuses them (`403`) for everybody.

Sharing an encrypted image (public, or with a member project) lets the other project make volumes of it, and so read its data: the key travels with the image, as in Cinder.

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
