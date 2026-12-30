# Database as a Service (Trove-like)

PostgreSQL and MariaDB as a VM or a container, created with one call. On a VM an agent makes users and databases, changes settings and says how the database is.

## Architecture

- `database-api` (controller, port 8019): tables `db_instances`, `db_tasks`, `db_backups`, `db_log_series` and `db_logs`. No new worker; the service calls compute, block-store, file-store, container and networking through their APIs with the caller's token.
- Create and delete run in a background thread. Statuses: `building`, `active`, `stopped`, `updating` (another size), `deleting`, `error`. The thread says every 15 seconds that it is there. A `building`/`deleting` row that nobody has worked on for 2 minutes, because its database-api was restarted, is marked `error` (delete it again to clean up); what the database-api of another controller works on goes on. A backup is followed by another database-api. An instance can be deleted while it is being built: the build stops at its next step, and the delete then removes what it made.
- Every instance gets its own security group: ingress on the engine port from `allowed_cidr` (default: the CIDR of the network's first subnet), egress allow-all. `0.0.0.0/0`, IPv6 and prefixes wider than /8 are rejected.
- The admin password is randomised when not given (`A-Za-z0-9_-`, 12-64 characters), returned once at create, and not stored. The server and the container are given only the hash that the engine keeps (SCRAM-SHA-256 for PostgreSQL, `mysql_native_password` for MariaDB), because every member of the project, a `reader` too, can read the user data of a server and the environment of a container. A hash can be guessed offline when the password is weak: leave the password out, or choose a random one.
- Instances made by 1.0.43 or older show their password there. Change it in the database (`ALTER USER`); what is shown is then of no use.
- Every 30 seconds the state of the server or container is followed: `stopped` when it was shut off, `error` when it failed or was deleted (`error` says which), and `active` again when it is back. How the database itself is, is in `health` (below).
- MariaDB on a VM does not look up the names of its clients (`skip-name-resolve`, as in the container image), so a user is limited to addresses, `'app'@'10.0.0.%'`, not to host names.

## Matrix

| backend | local | block | file |
|---|---|---|---|
| vm + postgresql | yes | yes | rejected (422) |
| vm + mariadb | yes | yes | yes, not recommended |
| container | yes (Docker volume `ct-<id>-data`) | rejected | rejected |

Postgres on NFS failed at `pg_createcluster` (root squash) in the lab, so that combination is rejected.

## Readiness

- VM: when its agent (below) sees the database for the first time. Limit 900 seconds from when the server is `ACTIVE`; before that the server may take 900 seconds too (its image may have to be copied first), and the volume of a restore an hour.
- Container: the log is watched until the ready line appears after the init-finished line. Limit 300 seconds.

## The agent

CloudX has no way into the network of a project, so a program on the server of the instance calls `database-api` every 10 seconds. It says how the database is, and is told what to do. It runs as root (`cloudx-db-agent.service`), logs in to the engine through its socket, and downloads its current version from `database-api` by itself.

- The user data of the server holds a token that works once. With it the server registers a token that it made itself, and CloudX stores only the hash of that. Whoever reads the user data later can do nothing with it.
- The agent is given the hash of a password, never the password. CloudX stores no password either: each one is in the answer to one request.
- `database_public_url` has to be reachable from the server for as long as the instance lives, not only at the first boot. With internal TLS its certificate has to be one that the server trusts.
- Containers have no agent. Instances made by an older version have none and run on as they are; everything in this chapter answers `409` for them. A backup of such an instance, restored into a new one, gives one with an agent.

`GET /instances/{id}` shows `health`: `up`, `down` (`health_error` says why), `unknown` (the agent was silent for 60 seconds, or the server was just started) or `restarting`; also `version`, `connections`, `max_connections` and `disk` (bytes of the disk that holds the data).

### Users and databases

```
cloudx database db create <instance> <name>
cloudx database user create <instance> <name> --database <db> --database <other-db>
cloudx database user grant <instance> <user> <db>
cloudx database user revoke <instance> <user> <db>
cloudx database user set-password <instance> <user>
cloudx database reset-password <instance>                   # of the administrator
```

`db list`, `db delete`, `user list` and `user delete` take the same names. Every password is made at random unless `--password` gives one.

- Names are lower case letters, digits and `_`, a letter first, at most 32. A request answers `202`; the agent does it within some 10 seconds and in the order of the requests, so a user can be made right after its database. What failed is shown with its `error` in the list.
- A user may do everything in its databases and nothing in the others. In PostgreSQL the users of a database share what they make: they act as one role that owns it (`cloudx_db_<name>`).
- What the administrator makes by hand is listed too, as far as the names allow it. The administrator, other superusers and the databases of the engine are not listed and cannot be changed here.
- Deleting a database ends the connections to it.

### Settings and restart

```
cloudx database settings <instance>
cloudx database settings <instance> --available
cloudx database settings <instance> --set max_connections=300 --set work_mem=16 --unset shared_buffers
cloudx database restart <instance>
```

- PostgreSQL: `max_connections`, `shared_buffers`, `effective_cache_size`, `work_mem`, `maintenance_work_mem`, `statement_timeout`, `idle_in_transaction_session_timeout`, `log_min_duration_statement`. MariaDB: `max_connections`, `innodb_buffer_pool_size`, `max_allowed_packet`, `tmp_table_size`, `max_heap_table_size`, `wait_timeout`, `slow_query_log`, `long_query_time`. Values are whole numbers, sizes in MB.
- `restart_needed` says that something takes effect at the next restart: `max_connections` and `shared_buffers` of PostgreSQL, and a setting that was taken away from MariaDB.
- When the engine does not start with new settings, the agent puts back those of its last good start and starts it again; `restart_error` says so. The same happens when the server boots with settings that keep the engine from starting.
- Settings are in a file on the disk of the system, so a restored backup begins with the defaults. Whether [logs are kept](#a-point-in-time) is there too.

### Another size

```
cloudx database resize <instance> --flavor medium --size 20
```

For a VM: another flavor, a larger volume (block storage), or both. The server stops for it; in the lab an instance was away for about 35 seconds. The status is `updating` until it is as before. When a step fails, the volume is attached again, the server is started, and `error` says what went wrong. When even that is not possible, or `database-api` restarts in the middle, the status is `error` and the same request can be made again.

### Quota, policy, events and metrics

- `max_databases` (10) is a quota of the project, and of the domain. Servers and volumes of an instance count in their own quotas too.
- The actions are `database:*`, see [policy.md](policy.md). A rule on `database:instance:reset_password` decides who can become the administrator of a database.
- Events are `database.*`, and the metrics `db_up`, `db_connections`, `db_connections_percent`, `db_disk_percent` and, of a replica, `db_replica_lag` (every 30 seconds) can be used in alarms, see [telemetry-billing-events.md](telemetry-billing-events.md).

## An image with the packages

An instance on a VM installs its engine with `apt` at the first boot, which needs the package mirrors and takes minutes. On a compute node, as root:

```
sudo scripts/build-db-image.sh --base-image ubuntu-24.04.img             # uploads db-ubuntu
sudo scripts/build-db-image.sh --base-image ubuntu-24.04.img --dry-run   # only prints the steps
```

The image has both engines, neither of them running, and no database. Any Ubuntu image still works.

## Configuration

`cloudx.conf`: `database_api_url`, `database_public_url`. The second must be reachable from the tenant network (in the lab: `http://172.20.0.118:8019`). Make sure the file ends with a newline before adding lines.

## CLI

```
cloudx database create pg --engine postgresql --backend vm --network <net> --image <img> --flavor small --storage block --size 5
cloudx database list | show | start | stop | restart | resize | settings | reset-password | delete
```

## Backup and restore

VM + block instances only. A backup is a crash-consistent copy of the data volume: block-store-worker takes an LV snapshot, exports it to the backup bucket (MinIO), then deletes the snapshot. PostgreSQL and MariaDB recover from such a copy through the WAL or redo log, as after a power loss. This applies to all block-store volume backups, not only databases.

```
cloudx database backup create <instance> [--name N]
cloudx database backup list
cloudx database backup restore <backup> <new-name> --network <net> --image <img> --flavor <f>
cloudx database backup delete <backup>
```

- A restore always creates a new instance (volume from the backup, new VM, new security group). A new admin password is randomised and shown once; the old password is no longer used (`ALTER USER` at boot). Users and databases come from the backup, with their passwords.
- Use the same Ubuntu image as the source instance: the engine's major version must match.
- A backup stays after the instance is deleted and must be deleted separately. A backup that a restore is using cannot be deleted (409).
- Container, local storage and file are rejected (422).

For comparison: Trove stores backups in Swift and a restore creates a new instance (docs.openstack.org/trove, "Backup and restore a database"). The difference: a backup here is a volume copy, not a dump taken through the agent.

### Schedule and retention

```
cloudx database backup schedule <instance> --every 6 --keep 7
cloudx database backup schedule <instance> --off
```

`cloudx-reaper` runs it (one cycle every `reaper_interval`, so precision is about 10 minutes): an `active` instance whose last scheduled backup is older than `--every` hours (or has none) gets a new backup. Then `available` scheduled backups beyond the newest `--keep` are deleted. Manual backups and `error` backups are never deleted automatically. Schedules are for VM + block only; `--every` is at least 1. If the reaper is down there are no scheduled backups and no retention.

## A point in time

VM + block instances with an agent. Between two backups the agent sends the logs of the engine (WAL of PostgreSQL, binary log of MariaDB) to the object store. A new instance can then be made as the old one was at any second.

```
cloudx database pitr enable <instance> --keep-days 7
cloudx database pitr show <instance>
cloudx database restore-to-time <instance> <new-name> --time "2026-12-29 14:05:00" --network <net> --image <img> --flavor <f>
cloudx database pitr disable <instance>
```

- `pitr enable` restarts the database once, for some seconds. When it does not start with its logs, it goes on without them, and `pitr.error` of `database show` says so. A backup schedule is needed; without one, a backup every 24 hours is set.
- The first backup is made by `cloudx-reaper` in its next round (some 10 minutes). The range begins when that backup is finished. `pitr show` lists what can be restored; `database show` has the current range under `pitr`.
- Times are UTC unless they have an offset (`2026-12-29T21:05:00+07:00`), and are compared with the clock of the server of the database. A change is in the new instance when it was committed before that second.
- A log is closed and sent every 45 seconds when something was written, so what is not older than about a minute can still be lost with its server.
- The new instance is made like a restored backup: another server, volume and security group, and a new admin password. The old one is not touched. It can be gone already: its id still works for `pitr show` and `restore-to-time` for as long as one of its backups is there. `pitr` is off in the new instance.
- A restore plays all changes since the backup back. The more there are, the longer it takes: a shorter `--every` of the backup schedule makes it faster.
- `--keep-days` (1 to 35) keeps scheduled backups longer than `--keep` says, where these days need them.

### Where the logs are

In a bucket `cloudx-db-<instance id>` of the project, compressed. They count in its quota and on its bill. The server has no key of the object store: for every log it is given a [signed URL](object-storage.md#signed-urls), so the public address of the object store has to be reachable from the network of the instance (`gateway_base_url` in `object-store-api.conf`).

- Logs that no backup needs are deleted by `database-api`, and the bucket too when an instance and all of its backups are gone.
- Do not change that bucket. Deleting objects in it breaks the ranges that need them.
- When a log is missing (deleted on the server, or `RESET MASTER` in MariaDB), a new range begins, and with it a new backup is made. The range before it stays usable. A restore never passes over a gap.

### When the logs do not arrive

They wait on the disk of the database, and `pitr.error` says why. After 10 minutes there is an event `database.pitr.error`. When the disk is 90% full and they still cannot be sent, the agent deletes them, so that the database goes on; a new range begins then.

An administrator of the database can switch its logs off in SQL (`ALTER SYSTEM` in PostgreSQL, `SET sql_log_bin = 0` in MariaDB). What is done so cannot be brought back. MariaDB has to be 10.8 or newer (Ubuntu 24.04 has 10.11).

## Replicas

VM + block instances with an agent. A replica is another instance with a copy of the primary that gets every change from it (streaming replication in PostgreSQL, GTID in MariaDB). Programs can read from it, and it can become the primary when it is told to. That never happens by itself.

```
cloudx database replica create <instance> <name>
cloudx database replica list <instance>
cloudx database promote <replica>
cloudx database replica rebuild <replica>
```

- A primary has three replicas at most. Each is a server and a volume like those of the primary (`--flavor` gives it another flavor, `--image` another image when that of the primary is gone; the version of the engine has to be the same), on another compute node while one has room. It counts in `max_databases` and in the quotas of servers and volumes.
- The copy is a backup of the volume, so it takes as long as one. The primary goes on meanwhile. MariaDB restarts once for its first replica, unless [logs are kept](#a-point-in-time) already.
- Replication is asynchronous: a change is there first on the primary, and on the replicas a moment later. `replica list` shows `lag`, the seconds that a replica is behind, and `replication`: `ok`, `connecting`, `promoting`, `error`, `rebuild` (it cannot follow any more) or `unknown` (its agent is silent).
- Nobody can write to a replica, the administrator neither. Users, databases, passwords, backups and a point in time are those of the primary, and are refused with `409` on a replica. Settings, size and restart are its own; it begins with the settings of the primary.
- A replica that is away is waited for: the primary keeps the changes for it, up to a quarter of its disk. After that the replica has to be rebuilt.
- The volume of a primary can only grow to the size of its replicas: enlarge these first.

### The address

With its first replica the database gets a network load balancer (it counts in that quota). `host` of `database show` is its address from then on, and it stays the same whoever is the primary:

- `host:port` (5432 or 3306) is the primary, for reading and writing.
- `host:read_port` (5433 or 3307) are the replicas, for reading. While no replica follows, it is the primary.

**Programs have to be given this address once.** The address of before (`own_host`) goes on working until the first promotion. The load balancer stays when the last replica is deleted, and goes with the last instance. When it cannot be made, `address_error` says why, and it is tried again every 30 seconds. The addresses of the clients are kept, so `allowed_cidr` is what decides, as before.

### Another primary

`cloudx database promote <replica>`:

- **The primary answers.** It stops, all its last changes get to the replica, and the replica takes over. Nothing is lost. The primary of before becomes a replica. Programs are cut off for some seconds and have to connect again. When the primary does not stop (a transaction of more than 20 seconds holds MariaDB), or the replica does not get the last changes within a minute, everything stays as it was, and `error` of the replica says why. A replica that is more than 30 seconds behind is refused.
- **The primary does not answer.** What did not reach the replica is lost. The command says how many seconds that can be, and asks; in the API it is `accept_loss`. Then the server of the primary is powered off and its security group closed, so there are never two primaries. When another replica has more of the changes, that one has to be promoted. The primary of before is shown with `replication: rebuild`: `replica rebuild` makes a new replica in its place.
- **The node of the primary does not answer.** Then nobody can power off its server, and the promotion is refused. With [instance HA](ha.md) a protected server comes back on another node by itself. Without it, an operator who is certain that the node is off says so with `forced_down`, and the promotion can be asked for again.

The backup schedule, the backups and the kept logs go to the new primary. For a point in time a new range begins with its next backup, so there is a gap between the last log that the primary of before had sent and that backup.

A connection to a server that was powered off is not closed by anybody: the client waits for an answer until its own timeout. Give it one (`connect_timeout` and `tcp_user_timeout` in PostgreSQL clients, a read timeout in those of MariaDB).

A program that keeps its connections open has to test them: one that was made to a replica before it became the primary stays read-only in MariaDB.

## Automatic cleanup

The `cloudx-reaper` unit (controller, root) deletes `error` instances that failed during build (never had a `ready_at`) and are older than `reaper_max_age_hours` (24) in `/etc/cloudx/reaper/reaper.conf`. Instances that were once active and then failed are left alone. It also covers Container and File Store. `reaper_dry_run = true` only writes to the log. `error` backups are not cleaned up.

## Proven in the lab

container + postgres/mariadb (connection, wrong password rejected, data survives stop/start, clean delete); vm + postgres + block (connection, data); vm + mariadb + file (port open, auth rejected, SSH closed by the security group). Deleting leaves no volume, share or security group behind.

Backup and restore, VM + block: PostgreSQL 16 and MariaDB 10.11, with the backup taken while a client kept writing; the restore into a new instance carried the initial 1000 rows plus the rows that arrived during the backup, the old password was rejected and the new one worked, the source kept running, and no LV snapshot was left. The lab has no MinIO, so `mc` was temporarily replaced by an HTTP stub; the real MinIO path was not tested here.
