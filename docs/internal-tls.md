# Internal TLS

HTTPS on every API port of a deb install, one internal CA that every client trusts, and a switch you turn on per node. It is **off by
default**: a node that never runs `cloudx-manage tls enable` behaves exactly as before.

What it covers: the nginx-fronted APIs (the external ports), the dashboard and `object-store-api` (they have no nginx), the CLI, and the
service-to-service calls (they read the catalog URLs). RabbitMQ (`amqps`) and PostgreSQL (`sslmode=verify-full`) work from the client
side with no CloudX code; their servers are distro packages, so section 6 is a guide.

What it does not cover: client certificates (mTLS; tokens authenticate callers), certificates from a public CA or ACME (see 2), libvirt
(ssh is used), OVN, Ceph, MinIO and memcached, and the guest-facing metadata services, which stay plain on purpose (link-local).

## 1. How it works

- nginx ends TLS. Each API package keeps its `listen` line in `/etc/cloudx/tls/listen/<unit>.inc`; `tls enable` rewrites those files, asks
  `nginx -t`, and only then reloads. If the test fails every file is put back and nothing is reloaded.
- The dashboard and `object-store-api` read the marker `/etc/cloudx/tls/enabled` when they start and pass `--certfile` and `--keyfile` to
  gunicorn. `tls enable` and `tls disable` restart them when the marker changes.
- Clients trust the internal CA through `/etc/cloudx/tls/ca-bundle.pem` (the system CAs plus the internal one, so public hosts keep
  verifying). Services export it as `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE` and `PGSSLROOTCERT` when they load their configuration (a value you set yourself is kept). The CLI uses
  `CLOUDX_CA_FILE` or `ca_file` in `~/.cloudx/config`.

## 2. Make the CA and the certificates

Do this on one machine you trust, **not** on a node. `ca.key` never goes to a node.

```bash
cloudx-manage tls init-ca --dir ~/cloudx-ca
cloudx-manage tls issue --dir ~/cloudx-ca --name ctl01 --ip 172.20.0.171 --ip 172.20.0.170 --dns ctl01 --haproxy-pem
cloudx-manage tls issue --dir ~/cloudx-ca --name comp01 --ip 172.20.0.177 --dns comp01
```

Every address or name a client uses to reach the node goes in as `--ip` or `--dns`: the node's own address and, on a controller, the VIP.
`--name` is always a name too. A certificate lasts 365 days (`--days`); the CA 3650. To use your own CA or a public one, skip this section and
put your certificate and key in the place section 3 describes; `cloudx-manage tls bundle --ca YOUR-CA.crt` makes the bundle.

## 3. Put the files on each node

On every node, as root (`/etc/cloudx/tls` is `root:cloudx`, mode 0750):

```bash
install -d -m 750 -g cloudx /etc/cloudx/tls
install -m 644 ca.crt /etc/cloudx/tls/ca.crt
install -m 644 ctl01.crt /etc/cloudx/tls/node.crt
install -m 640 -g cloudx ctl01.key /etc/cloudx/tls/node.key
cloudx-manage tls bundle          # /etc/cloudx/tls/ca-bundle.pem
cloudx-manage tls status          # exit 1 when a certificate has under 30 days left, is wrong, or its key does not match
```

The bundle is harmless on its own: services start trusting the CA at their next restart. HAProxy's `ctl01.pem` goes to
`/etc/cloudx/tls/haproxy.pem` (0640 `root:haproxy`) on the controllers.

## 4. Switch a cluster

VMs keep running through this (the data plane does not use the APIs), but the APIs are unreachable for a short window.

1. Section 3 on every node, so every service trusts the CA.
2. `sudo cloudx-manage tls enable` on every node. It prints one line per switched API. A line `skipped: ... old snippet` is an nginx snippet
   from a package older than this feature (or one edited by hand, see the HA note below): reinstall the package with `--force-confnew`,
   then run `tls enable` again.
3. HA: change HAProxy as in section 5.
4. Change every `*_api_url` in the conf files from `http://` to `https://` (and the CLI users' `CLOUDX_AUTH_URL`), then
   `cloudx-manage catalog sync` on the auth node and restart the services. The CLI users also need the CA: `export CLOUDX_CA_FILE=/path/to/ca.crt`.

A way to move the clients first: at step 3 put TLS on the VIP side only (`bind ... ssl crt`) while the backends stay plain, change the URLs,
and switch the nodes later.

The way back is `cloudx-manage tls disable` on every node, the URLs to `http://`, and `catalog sync`.

**HA lab note.** The tutorial used to say: rewrite each `/etc/nginx/conf.d/cloudx-*.conf` to `listen <IP>:<port>;`. With this feature that
line lives in `/etc/cloudx/tls/listen/<unit>.inc` instead (not a conffile, so a package upgrade keeps it). `tls enable` keeps an address in
the line (`listen 172.20.0.171:8005 ssl;`). A node whose snippet was edited by hand still has the old form: take the package's snippet
(`apt install --reinstall -o Dpkg::Options::=--force-confnew <package>`), then write the address into the include.

## 5. HAProxy

The `mode http` listeners terminate TLS on the VIP and talk TLS to the controllers; the health check keeps working:

```
listen api_8005_auth
    bind 172.20.0.170:8005 ssl crt /etc/cloudx/tls/haproxy.pem
    mode http
    option httplog
    option forwardfor
    option httpchk GET /health
    http-check expect status 200
    default-server inter 3s fall 3 rise 2 check-ssl ssl verify required ca-file /etc/cloudx/tls/ca.crt
    server ctl01 172.20.0.171:8005 check
    server ctl02 172.20.0.172:8005 check
    server ctl03 172.20.0.173:8005 check
```

The `postgres` and `rabbitmq` listeners are `mode tcp`, so TLS passes through untouched; their certificates only need the VIP in the SAN (section 6).
`option forwardfor` and `X-Forwarded-Proto` keep working: nginx sets the protocol from its own socket.

## 6. RabbitMQ and PostgreSQL

Both need the node certificate and key of section 3 on the node (`/etc/cloudx/tls/node.crt`, `node.key`, `ca.crt`) and root. The services cannot
read `/etc/cloudx/tls`, so each command makes the service its own copy and one drop-in file; removing that file is the whole undo.

### 6.1 RabbitMQ

```bash
sudo cloudx-manage tls rabbitmq enable            # TLS on port 5671 (--port to change it)
sudo cloudx-manage tls check --host 172.20.0.171 --port 5671 --kind amqps
sudo cloudx-manage tls rabbitmq disable
```

- The TLS listener copies the address of each `listeners.tcp.*` line of `rabbitmq.conf` (a controller that binds its own address keeps doing so);
  with no such line it listens on every address. The settings go in `/etc/rabbitmq/conf.d/90-cloudx-tls.conf` (RabbitMQ 3.12 reads that directory),
  the copies in `/etc/rabbitmq/tls/`.
- RabbitMQ only reads its listeners at start, so `enable` **restarts the broker on this node**. In a cluster do one node at a time and wait for
  three running nodes in `rabbitmqctl cluster_status` before the next. The command checks `rabbitmq-diagnostics check_port_listener`; if the
  broker does not listen it removes the drop-in, restarts the broker again and fails.
- The plain listener stays open. Close it (remove the `listeners.tcp` line, restart) once every client uses `amqps`.
- HAProxy: the `rabbitmq` listener is `mode tcp`, so add a second one next to it for the TLS port and keep both until the clients moved:

```
listen rabbitmq_tls
    bind 172.20.0.170:5671 tcp-ut 30s
    option tcp-check
    option clitcpka
    option srvtcpka
    default-server inter 3s fall 3 rise 2
    server ctl01 172.20.0.171:5671 check
    server ctl02 172.20.0.172:5671 check
    server ctl03 172.20.0.173:5671 check
```

- Clients: `rabbitmq_url = amqps://cloudx:PASSWORD@172.20.0.170:5671/`, then restart the services. pika verifies the broker and its name with
  the default CA store, which is the bundle of section 3.

### 6.2 PostgreSQL

```bash
sudo cloudx-manage tls postgres enable
sudo cloudx-manage tls check --host 172.20.0.170 --port 5432 --kind postgres
sudo cloudx-manage tls postgres disable
```

- **A Debian cluster** (what `cloudx-controller` recommends on a single controller): one drop-in `conf.d/90-cloudx-tls.conf` in each online cluster
  (`ssl = on`, the certificate and key copies in `/etc/postgresql-common/cloudx-tls/`, TLS 1.2 or later), `pg_ctlcluster reload`, and a check
  that the cluster reports `ssl` on. A cluster that does not is put back and reloaded. No restart is needed.
- **Under Patroni** (the HA tutorial) the settings belong to the whole cluster and live in etcd, so the command **changes nothing but the copies on
  this node** and prints the cluster-wide command. Run `enable` on every node, then the printed command once, on any node:

  ```bash
  sudo -u postgres patronictl -c /etc/patroni/config.yml edit-config \
    -s postgresql.parameters.ssl=on \
    -s postgresql.parameters.ssl_cert_file=/etc/postgresql-common/cloudx-tls/server.crt \
    -s postgresql.parameters.ssl_key_file=/etc/postgresql-common/cloudx-tls/server.key \
    -s postgresql.parameters.ssl_min_protocol_version=TLSv1.2
  ```

  Patroni shows the change, asks, and reloads the members; nothing restarts. To go back, `tls postgres disable` prints the matching line
  (`-s postgresql.parameters.ssl=off`; use `-s postgresql.parameters.ssl=` and the same for the three file settings to take the keys out
  completely) and leaves the copies, because the cluster still points at them until you apply it. Delete the copies afterwards.
- HAProxy needs nothing: the `postgres` listener is `mode tcp`, and PostgreSQL negotiates TLS inside the connection. Through the VIP the leader answers
  with its own certificate, so the VIP must be in every node's SAN (section 2).
- Clients: add `?sslmode=verify-full` to every `database_url` and restart. libpq reads the CA from `PGSSLROOTCERT`, which is the bundle.
  Plain connections stay possible until you add `hostssl` lines (in `pg_hba.conf`, or `postgresql.pg_hba` in Patroni) and remove the plain ones.

### 6.3 Check what a port serves

`cloudx-manage tls check --host H --port P --kind https|amqps|postgres|libvirt [--ca FILE]` does a real handshake with the internal CA and prints the
protocol, the certificate name and the days left; it exits 1 and says why when the name or the CA does not match, or when the port is plain
(`does not offer TLS` for PostgreSQL). Without `--ca` it uses `/etc/cloudx/tls/ca-bundle.pem`. `--kind libvirt` (port 16514 of a compute
node) presents this node's libvirt client certificate, because libvirtd asks for one; pass `--ca /etc/pki/CA/cacert.pem` there.

### 6.4 Live migration (libvirt and QEMU)

`cloudx-manage tls issue ... --libvirt` makes a certificate for a compute node that libvirtd and QEMU use on both ends of a live migration
(server and client use, `OU=libvirt`), and `sudo cloudx-manage tls libvirt enable|disable` installs it or takes it away. The steps, what the
command changes and the worker setting (`live_migration_tls`) are in [live-migration.md](live-migration.md#live-migration-over-tls).

### 6.5 Signing the instance identity

`cloudx-manage tls issue ... --signing` makes a certificate that only signs (`NAME.signing.crt` and `.key`, key usage digital signature,
extended key usage e-mail protection, no server or client use). `metadata-api` signs the instance identity document with it; see
[metadata-service.md](metadata-service.md#identity-signed-with-a-certificate).

Not covered: the traffic between the RabbitMQ nodes (Erlang distribution), etcd and the Patroni API stay plain on the cluster network.

## 7. Renewing

```bash
cloudx-manage tls status                                              # on each node: how many days are left
cloudx-manage tls issue --dir ~/cloudx-ca --name ctl01 --ip ... --force   # on the CA machine, same names as before
# copy the new .crt and .key to the node, then:
sudo systemctl reload nginx && sudo systemctl try-restart cloudx-dashboard cloudx-object-store-api
```

Renew one node at a time; the others keep serving.
