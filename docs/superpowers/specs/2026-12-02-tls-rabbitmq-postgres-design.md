# TLS on the RabbitMQ and PostgreSQL servers (design)

Follows the internal TLS feature (PR #183), which covered the HTTP APIs and the client side of `amqps` / `sslmode`. This closes the
server side so the message bus and the database are encrypted too.

## Goals
- `cloudx-manage tls rabbitmq enable|disable` and `tls postgres enable|disable` turn TLS on or off for the broker and the database
  on this node, from the node certificate that `tls bundle` / the guide already put in `/etc/cloudx/tls`.
- A bad result is never left behind: the node is put back as it was and the command says why.
- `cloudx-manage tls check` does a real handshake against a host and port with the internal CA and reports protocol, name and expiry,
  so an operator (and the lab test) can see that a listener serves what it should.

## Non-goals
- Patroni is never changed by the tool: the settings live in etcd and apply to the whole cluster. The command copies the files on this
  node and prints the exact `patronictl edit-config` line.
- Erlang distribution, etcd and the Patroni REST API stay plain (cluster-ctl network).
- Closing the plain listeners is left to the operator, after the clients moved (a plain `listeners.tcp` line often lives in
  `rabbitmq.conf`; `hostssl` lines for PostgreSQL live in `pg_hba.conf` or in Patroni's `pg_hba`).
- HAProxy is not edited (the guide shows the lines).

## Constraints
- The node key is `root:cloudx` 0640 and `/etc/cloudx/tls` is 0750, so the services cannot read it. Each service gets its own copy:
  `/etc/rabbitmq/tls/` (owner rabbitmq) and `/etc/postgresql-common/cloudx-tls/` (owner postgres, key 0600).
- RabbitMQ 3.12 reads `/etc/rabbitmq/conf.d/*.conf`; the Debian PostgreSQL reads `conf.d` of each cluster. Our settings go in one
  drop-in (`90-cloudx-tls.conf`) so removing it is the whole undo.
- RabbitMQ only reads listeners at start: enabling restarts the broker on this node. In a cluster the operator does one node at a time.
- Services run commands through `shared.proc.run` (a repository test forbids `subprocess`).

## Approaches considered
1. Documentation only (what the guide had): no way to know it works, easy to get key ownership wrong. Rejected.
2. Edit the main config files in place: harder to undo and fights with packages. Rejected for a drop-in.
3. Drop-in plus verification and rollback, Patroni printed not applied (chosen by Sandy on 2026-12-02).

## Design
- `services/shared/tls_servers.py`: `rabbitmq_enable/disable`, `postgres_enable/disable`, `probe`. Paths, `run` and the chown function
  are parameters so tests use a temp tree.
- RabbitMQ: the TLS listener copies the address of each `listeners.tcp.*` line in `rabbitmq.conf` (a controller binds its own address)
  with the port `--port` (default 5671); with no such line it listens on 5671 for every address. Settings: `listeners.ssl.*`,
  `ssl_options.cacertfile/certfile/keyfile`, `ssl_options.verify = verify_none`, TLS 1.2 and 1.3. After the restart
  `rabbitmq-diagnostics check_port_listener PORT` must pass, otherwise the drop-in is removed, the broker restarted and the command fails.
- PostgreSQL, Debian clusters (`pg_lsclusters`): drop-in with `ssl = on`, `ssl_cert_file`, `ssl_key_file`, `ssl_min_protocol_version`;
  `pg_ctlcluster reload`; `SHOW ssl` must say `on`, otherwise undone and reloaded.
- PostgreSQL under Patroni (`/etc/patroni/config.yml` exists): copy the files, print the `patronictl edit-config -s ...` line (and the
  undo for `disable`), change nothing else.
- `check`: `--kind https|amqps|postgres`; postgres sends the SSLRequest packet before the handshake. Exit 1 on any failure.

## Left to the builder
Wording of messages; which options `check` accepts beyond host, port, kind and `--ca`.
