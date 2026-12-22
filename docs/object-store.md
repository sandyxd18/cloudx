# Object store (Swift)

`object-store-api` (port 8007) keeps files of any kind as objects in buckets. A bucket belongs to a project. Its content lives in a storage
backend that an admin sets up as a bucket type: MinIO or another S3 store, or a directory. The API is CloudX's own, so S3 and Swift
clients do not work with it.

CLI: `cloudx object-store ...`. In the dashboard: Storage > Object Store, and Administration > Bucket types.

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
| Another project | a public bucket as above; one that is [shared](#sharing-a-bucket) with it, by the id; any other answers `404` |
| Whoever has a [signed URL](#signed-urls) | the one object the URL is for |
| Without a login, a private bucket | `401`, the same as a bucket that does not exist |
| A domain token | the buckets of the projects of its domain |
| An admin | reads every bucket |

What each project member may do can be narrowed with the `object-store:*` actions of [policy.md](policy.md).

`endpoint_url` in the answers is `<gateway_base_url>/storage/<bucket>/` when `gateway_base_url` (the address of the dashboard) is set in
`/etc/cloudx/object-store-api/object-store-api.conf`, else the public address of the service from the catalog.

## Sharing a bucket

```
cloudx object-store acl allow photos --read --project <project id>
cloudx object-store acl allow photos --read --write --user <user id>
cloudx object-store acl show photos
cloudx object-store acl deny photos --write --user <user id>
cloudx object-store acl clear photos
```

| Permission | What it allows |
|---|---|
| `read` | List, download and copy the objects. |
| `write` | Upload (also in parts), replace, change and delete objects. It does not include `read`. |

Projects and users are named by id. A user keeps the access whatever project they work in. They use **the id of the bucket**, since its name is
only unique in its project; `cloudx object-store list --shared` (`GET /buckets?shared=true`) lists what is shared with the caller, and the
dashboard shows it under "Shared with me". Old versions, settings and the list itself stay with the project of the bucket, and what others upload
counts for its limits.

`GET`, `PUT` and `DELETE /buckets/{bucket}/acl`; the body is `{"read": {"projects": [], "users": []}, "write": {...}}`, at most 100 ids in each list.
`PUT` replaces all of it. Ids are not checked: one that does not exist gives access to nobody.

## Signed URLs

```
cloudx object-store object sign photos 2026/cat.jpg --expires-in 86400
cloudx object-store object sign photos inbox/report.pdf --method put      # then: curl -T report.pdf "<url>"
cloudx object-store cancel-signed-urls photos
```

A signed URL reads (`GET`, `HEAD`) or writes (`PUT`) one object without a login, for 1 second to 7 days (`expires_in`, an hour by default).
Whoever has it can use it, so treat it like a password. Only members of the bucket's project make them (`POST /buckets/{bucket}/signed-urls` with
`key`, `method`, `expires_in`), and only for what they may do themselves. A URL keeps working when the user who made it is disabled or removed.

One URL cannot be taken back alone. `DELETE /buckets/{bucket}/signed-urls` cancels all of the bucket. A URL that is changed, over or cancelled
answers `403`, the same as one for a bucket that does not exist.

The URL goes through the dashboard when `gateway_base_url` is set, else to the public address of the service. That address must be one that the reader can reach.

## Limits

```
cloudx object-store set-limits photos --max-bytes 10G --max-objects 5000      # none takes a limit away
cloudx object-store usage
cloudx auth project quota set <project> max_buckets=20 max_object_gb=1000     # admin
```

| Limit | Set by | Default |
|---|---|---|
| `max_bytes`, `max_objects` of a bucket (`PATCH /buckets/{bucket}`) | members of the project | none |
| `max_buckets`, `max_object_gb` (GiB, over all buckets) of a project | an admin | 100 and 500 |
| the same two, over all projects of a domain | an admin (dashboard: Projects & users > Domains) | none |

Bytes are those of objects, old versions and the parts of unfinished uploads; `max_objects` counts the objects only. What goes over a limit answers
`413`, before the content is sent if the request says how long it is. Nothing is ever deleted for a limit: one that is set below what is there only
stops growth. When auth-api does not answer, the limits of projects and domains are not checked (the log says so).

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
| Upload | `PUT /buckets/{bucket}/objects/{key}` with the content as the body, at most 5 GiB (`413`); larger ones go [in parts](#large-objects-in-parts). A form with a `file` field, as CloudX 1.0 clients send, still works. The object changes when the whole content is stored; a failed upload leaves the old one. `If-None-Match: *` refuses to replace (`412`). |
| Key | 1 to 1024 bytes. `/` has no meaning for the store; `a` and `a/b` can both exist. |
| Type | the `Content-Type` of the upload. Objects are always sent with `Content-Security-Policy: sandbox`, so scripts in an HTML page do not run. |
| Metadata | `X-Object-Meta-<name>` headers, returned with `GET` and `HEAD`: up to 64, names of letters, digits and `-`, values of printable ASCII up to 256 characters. |
| Expiry | `X-Delete-After` (seconds from now) or `X-Delete-At` (seconds since 1970). After it the object answers `404`, and is removed within a few minutes. |
| Change | `PATCH` with `metadata` (replaces all of it), `content_type`, `expires_at` (`null`: no expiry). |
| Download | `GET` with one `Range`, `If-None-Match` (`304`) and `If-Match` (`412`); `HEAD` for the headers alone. `ETag` is the MD5 of the content, for an object sent in parts the MD5 of the MD5s of its parts and their number (`<md5>-<n>`, as in S3); objects stored before 2.0 have none. `version_id=<id>` reads an [old version](#versions). |
| Copy | `PUT` with `X-Copy-From: <bucket>/<key>` (URL-quoted) and no body. The caller must be able to read the source, which is at most 5 GiB; `?version_id=<id>` after it copies an old version. Type and metadata come along unless the request gives others. |
| List | `GET /buckets/{bucket}/objects` with `prefix`, `delimiter`, `marker`, `limit` (1 to 1000). In byte order of the keys. With a delimiter, keys that contain it after the prefix are given once, in `prefixes`. `next_marker` is the `marker` of the next page, `null` on the last. |

## Large objects, in parts

`cloudx object-store object put` sends a file over 64 MiB in parts by itself, and sends a part again when the network or the server fails. With the API:

| | |
|---|---|
| `POST /buckets/{bucket}/uploads` | `{"key", "content_type", "metadata", "expires_at"}`; answers the `id` of the upload. |
| `PUT .../uploads/{id}/parts/{number}` | The content of the part as the body, at most 5 GiB. Numbers 1 to 1000, in any order and at the same time; the same number again replaces the part. Answers its `etag`. |
| `GET .../uploads/{id}` | What has arrived. `GET .../uploads` lists the uploads of the bucket. |
| `POST .../uploads/{id}/complete` | The parts, by number, become the object. `{"parts": [{"number": 1, "etag": "..."}]}` names the parts to use and checks them; without a body all are used. `If-None-Match: *` refuses to replace. |
| `DELETE .../uploads/{id}` | Drops the upload and its parts. |

Until `complete` the object is what it was. Completing copies nothing, the parts stay what they are in the backend. An upload that is not completed is
dropped after 7 days; `cloudx object-store upload list` and `upload abort` do it sooner.

## Versions

```
cloudx object-store set-versioning photos enabled
cloudx object-store object versions photos --key 2026/cat.jpg
cloudx object-store object get photos 2026/cat.jpg --version-id <id> --out old.jpg
cloudx object-store object restore photos <version id>
cloudx object-store object delete photos 2026/cat.jpg --version-id <id>      # for good
```

A bucket keeps no versions until versioning is enabled. From then on:

- Replacing an object keeps the old content as an old version, also content from before versioning was enabled.
- Deleting an object, or its expiry, keeps the content too and puts a delete marker on top. The object answers `404` and is not listed.
- Deleting a version (`DELETE .../objects/{key}?version_id=<id>`) is for good. When it was the object itself, or the marker on top, the version
  before it is the object again.
- Restoring (`POST /buckets/{bucket}/versions/{id}/restore`) copies nothing: the old version becomes the object, and what was the object
  becomes an old version. A restored object has no expiry.
- `PATCH` on an object changes the object in place and makes no version.

Old versions are for the project of the bucket only, also when the bucket is `public-read`. `suspended` keeps the versions there are, content stored
while versioning was enabled included, and adds no others; `off` does not come back. Old versions use space: `size_bytes` of a bucket is that of its objects, `other_bytes` that of
old versions and unfinished uploads.

## Lifecycle rules

```
cloudx object-store lifecycle add photos --prefix tmp/ --expire-days 7
cloudx object-store lifecycle add photos --old-version-days 30 --abort-upload-days 2
cloudx object-store lifecycle show photos
cloudx object-store lifecycle clear photos
```

| Rule | What it does |
|---|---|
| `expire_days` | Deletes objects that many days after they were stored. With versioning they become old versions. |
| `old_version_days` | Deletes old versions for good that many days after they were replaced or deleted. |
| `abort_upload_days` | Drops unfinished uploads that many days after they were started. |

`PUT /buckets/{bucket}/lifecycle` sets all rules of a bucket at once (at most 100), each with an optional `prefix`. New rules are carried out within a few
minutes, **also on objects that are old enough already**, and then every hour.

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

A bucket is `cx-<id>` in the backend and an object, or each part of a large one, is `o/<random id>`; the names users see are only in the database. **Back up the database
together with the backend: one without the other is not readable.** Buckets made before 1.0.26 and objects stored before 2.0 stay where
they are, under their own names.

Content that is replaced or deleted is taken from the backend about a minute later (an hour for an object in parts, for those who are still reading it) by a thread of the API (one controller at a
time; `object_store_sweep_interval`, in seconds, 0 turns it off). What the backend refuses is tried again, after 2 minutes at first and
once a day at most. The table `object_store_garbage` says what is left and why:

```
sudo -u postgres psql -d cloudx -c "SELECT backend_bucket, backend_key, attempts, not_before, last_error FROM object_store_garbage WHERE attempts > 0"
```

An upload that dies with its process is found the same way, after 24 hours.

## Upgrading from 1.0

- Run `cloudx-manage db sync object_store` on the first controller right after its packages are installed, then upgrade the other
  controllers without delay: an object stored by a new controller is not found by one that still runs 1.0.
- If a bucket had two rows for one key (two uploads at once in 1.0), the newest stays. Sizes and counts of buckets are recalculated; 1.0
  counted a replaced object twice.
- The oldest bucket type becomes the default.
- Private buckets can be read with a login from any network. 1.0 refused every address that was not in a few fixed ranges.
- Deleting a bucket that has objects, old versions or unfinished uploads needs `force=true` (`--force`); 1.0 deleted them without asking.
- `limit` of a listing is at most 1000 (`422` above it).
- Every project gets a limit of 100 buckets and 500 GiB (run `cloudx-manage db sync auth` too). A project that is over it keeps what it has but cannot
  store more: raise its `max_object_gb` first.
