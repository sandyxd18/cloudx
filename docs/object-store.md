# Object store (Swift)

`object-store-api` (port 8007) keeps files of any kind as objects in buckets. A bucket belongs to a project. Its content lives in a storage
backend that an admin sets up as a bucket type: MinIO or another S3 store, or a directory. The API is CloudX's own, so S3 and Swift
clients do not work with it.

CLI: `cloudx object-store ...`. The dashboard has a Buckets page.

## Buckets

```
cloudx object-store create photos                          # private, on the default bucket type
cloudx object-store create site --visibility public-read   # everybody can read it
cloudx object-store set-visibility photos public-read
cloudx object-store delete photos --force                  # with the objects in it; without --force a bucket must be empty
```

A name is unique in its project, not in the cloud. `GET /buckets/{name}` and everything below it also takes the id of the bucket.

| Who | What they reach |
|---|---|
| A member of the project | reads and writes its buckets, from any network |
| Everybody, without a login | reads objects of a `public-read` bucket and lists it. When several projects have a public bucket of one name, the name means the oldest; the id is exact |
| Another project | a public bucket as above; a private one answers `404` |
| Without a login, a private bucket | `401`, the same as a bucket that does not exist |
| A domain token | the buckets of the projects of its domain |
| An admin | reads every bucket |

What each project member may do can be narrowed with the `object-store:*` actions of [policy.md](policy.md).

`endpoint_url` in the answers is `<gateway_base_url>/storage/<bucket>/` when `gateway_base_url` (the address of the dashboard) is set in
`/etc/cloudx/object-store-api/object-store-api.conf`, else the public address of the service from the catalog.

## Objects

```
cloudx object-store object put photos cat.jpg --key 2026/cat.jpg --meta owner=ana --expires-after 86400
cloudx object-store object list photos --prefix 2026/ --delimiter /
cloudx object-store object show photos 2026/cat.jpg
cloudx object-store object get photos 2026/cat.jpg --out cat.jpg
cloudx object-store object copy photos 2026/cat.jpg archive
cloudx object-store object set photos 2026/cat.jpg --content-type image/jpeg --no-expiry
```

| | |
|---|---|
| Upload | `PUT /buckets/{bucket}/objects/{key}` with the content as the body, at most 5 GiB (`413`). A form with a `file` field, as CloudX 1.0 clients send, still works. The object changes when the whole content is stored; a failed upload leaves the old one. `If-None-Match: *` refuses to replace (`412`). |
| Key | 1 to 1024 bytes. `/` has no meaning for the store; `a` and `a/b` can both exist. |
| Type | the `Content-Type` of the upload. Objects are always sent with `Content-Security-Policy: sandbox`, so scripts in an HTML page do not run. |
| Metadata | `X-Object-Meta-<name>` headers, returned with `GET` and `HEAD`: up to 64, names of letters, digits and `-`, values of printable ASCII up to 256 characters. |
| Expiry | `X-Delete-After` (seconds from now) or `X-Delete-At` (seconds since 1970). After it the object answers `404`, and is removed within a few minutes. |
| Change | `PATCH` with `metadata` (replaces all of it), `content_type`, `expires_at` (`null`: no expiry). |
| Download | `GET` with one `Range`, `If-None-Match` (`304`) and `If-Match` (`412`); `HEAD` for the headers alone. `ETag` is the MD5 of the content; objects stored before 2.0 have none. |
| Copy | `PUT` with `X-Copy-From: <bucket>/<key>` (URL-quoted) and no body. The caller must be able to read the source. Type and metadata come along unless the request gives others. |
| List | `GET /buckets/{bucket}/objects` with `prefix`, `delimiter`, `marker`, `limit` (1 to 1000). In byte order of the keys. With a delimiter, keys that contain it after the prefix are given once, in `prefixes`. `next_marker` is the `marker` of the next page, `null` on the last. |

## Bucket types

```
cloudx object-store type create minio --driver s3 --config '{"endpoint_url": "http://10.0.0.5:9000", "access_key": "...", "secret_key": "...", "use_ssl": false}'
cloudx object-store type set minio --config '{"secret_key": "..."}'     # only the settings that change; null removes one
cloudx object-store type set minio --default
```

The secret key is stored as it is in the database and never shown again. The account needs to create and delete buckets called `cx-*`
and everything in them. The settings of the `filesystem` driver are only `root`
(default `/var/lib/cloudx/object-store`); with several controllers it must be shared storage, see [storage-backends.md](storage-backends.md#object-store).

## What is in the backend

A bucket is `cx-<id>` in the backend and an object is `o/<random id>`; the names users see are only in the database. **Back up the database
together with the backend: one without the other is not readable.** Buckets made before 1.0.26 and objects stored before 2.0 stay where
they are, under their own names.

Content that is replaced or deleted is taken from the backend about a minute later by a thread of the API (one controller at a
time; `object_store_sweep_interval`, in seconds, 0 turns it off). What the backend refuses is tried again, after 2 minutes at first and
once a day at most. The table `object_store_garbage` says what is left and why:

```
sudo -u postgres psql -d cloudx -c "SELECT backend_bucket, backend_key, attempts, not_before, last_error FROM object_store_garbage WHERE attempts > 0"
```

An upload that dies with its process is found the same way, after 24 hours.

## Upgrading from 1.0

- Run `cloudx-manage db sync object-store` on the first controller right after its packages are installed, then upgrade the other
  controllers without delay: an object stored by a new controller is not found by one that still runs 1.0.
- If a bucket had two rows for one key (two uploads at once in 1.0), the newest stays. Sizes and counts of buckets are recalculated; 1.0
  counted a replaced object twice.
- The oldest bucket type becomes the default.
- Private buckets can be read with a login from any network. 1.0 refused every address that was not in a few fixed ranges.
- Deleting a bucket that has objects needs `force=true` (`--force`); 1.0 deleted them without asking.
- `limit` of a listing is at most 1000 (`422` above it).
