# Database as a service (Trove/RDS-like) - design

Phase 3 of 4. Depends on phase 2 (container-api). No new worker: `database-api` orchestrates compute, block-store, file-store, container and networking through their public APIs.

## Components

- `database-api` (controller, port 8019): table `db_instances`, migration `database_0001`, registry entry `database`. Config keys `database_api_url`, `database_public_url` (URL a tenant VM can reach, for the ready callback). Unit `cloudx-database-api`.
- Create and delete run in a background thread that forwards the caller's `Authorization` header (same approach as orchestration), so quota and project ownership of the underlying resources are the caller's.
- Container-api gains `data_path` (named Docker volume `ct-<id>-data` mounted there, removed with the container). Not a host mount; phase 2 security rules are unchanged.

## Matrix

| backend | storage |
|---|---|
| vm | local (root disk), block (block-store volume), file (file-store NFS share) |
| container | local only (named volume) |

Anything else: 422. Engines: `postgresql` (apt `postgresql` on VM, image `postgres:16` in container), `mariadb` (apt `mariadb-server`, image `mariadb:11`). VM image: an Ubuntu cloud image chosen by name (`image`, required for vm).

## Create flow

Common: validate; create a security group `db-<id8>` allowing only the engine port from `allowed_cidr` (default: the network's subnet CIDR); row `building`.
- VM: [block] create volume; [file] create share network, share, access rule for the VM IP after the VM has an IP; create the server with rendered cloud-init (`shared/db_cloudinit.py`); [block] attach the volume once the server is ACTIVE. cloud-init waits (retry, bounded) for `/dev/vdb` or the NFS mount, puts the datadir in a subdirectory owned by the db user, installs and configures the engine, then calls `POST {database_public_url}/internal/db-ready/<id>` with a one-time token (only its sha256 is stored). Ready callback sets `active`.
- Container: `POST /containers` with engine image, env (password), `data_path`, cpu, memory, security group. Ready when the container is `running` and its logs contain the engine's ready line.
- Timeout (VM 15 min, container 5 min) or any failure: status `error` with a reason, resources are kept for inspection; delete cleans them.
- Delete (202): server or container, volume, access rule, share, share network, security group; each step tolerant of "already gone"; the row is removed last.
- db-api restart: rows left in `building` or `deleting` are marked `error` at startup (documented).

## API

`POST /instances`, `GET /instances`, `GET /instances/{id}`, `DELETE /instances/{id}`, `POST /instances/{id}/start|stop` (VM: compute start/stop; container: container start/stop), `POST /internal/db-ready/{id}`.
Create body: `name`, `engine`, `backend`, `network_id`, `storage` (default local), `size_gb` (block/file, 1-1000), `image`+`flavor` (vm), `cpu`+`memory_mb` (container), `allowed_cidr`, `password` optional.
Output: id, name, engine, backend, storage, status, error, host (IP), port, admin user (`postgres`/`root`), `password` only in the create response. Status: `building`, `active`, `stopped`, `error`, `deleting`. Name unique per project (409); visibility via `shared.domain`.

## Security

- Password: random 24 chars if absent; given ones must match `\A[A-Za-z0-9_-]{12,64}\Z`; never stored by db-api and returned once. It does sit in the compute user-data or the container env (limitation).
- `allowed_cidr` validated with `shared.fs_validate`-style rules: no 0.0.0.0/0, no IPv6, no mask wider than /8.
- Everything rendered into cloud-init is validated first (name, engine, device, ids); no raw user text is interpolated. The ready token is single-use and compared in constant time; the endpoint is the only unauthenticated one and does nothing but flip a `building` row to `active`.

## Deferred (release notes)

Backups and restore, database and user management inside the instance, replication, resize, version upgrade, parameter groups (all need an in-instance agent or exec). Container with block or file storage. The ready callback needs the VM to reach `database_public_url` (NAT via router works in the lab). NFS is not a good fit for database fsync behavior: available, not recommended. Container local data is lost if the node is lost. db-api restart during build marks the instance `error`.

## Tests

Pure: validators, cloud-init renderer (golden checks per engine and storage), ready-token. API with fake clients for compute, block, file, container, networking: each matrix cell, 422 for unsupported cells, cleanup on failure at every step, delete idempotence, isolation between projects, callback single-use. CLI. Lab proofs, four cells: postgres on vm/local, mariadb on vm/block, postgres on vm/file (the NFS risk: datadir as a subdirectory owned by the db user under root squash; if it cannot work, drop this cell and document), postgres on container/local. Each: connect and query from another instance, data survives stop/start, refused from a non-allowed address, delete leaves nothing behind.
