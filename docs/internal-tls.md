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

The `postgres` and `rabbitmq` listeners are `mode tcp`, so TLS passes through untouched; their certificates only need the VIP in the SAN.
`option forwardfor` and `X-Forwarded-Proto` keep working: nginx sets the protocol from its own socket.

## 6. RabbitMQ and PostgreSQL

Client side, nothing else to install:

- RabbitMQ: `rabbitmq_url = amqps://cloudx:PASSWORD@172.20.0.170:5671/`. pika verifies the broker and its name with the default CA store, which
  is the bundle above.
- PostgreSQL: add `?sslmode=verify-full` to the database URL. libpq reads the CA from `PGSSLROOTCERT`, which is the same bundle.

Server side (distro packages):

- RabbitMQ (`/etc/rabbitmq/rabbitmq.conf`): `listeners.ssl.default = 5671`, `ssl_options.cacertfile`, `ssl_options.certfile`, `ssl_options.keyfile`
  with this node's files. In the HA layout also move HAProxy's `rabbitmq` listener to the port you chose.
- PostgreSQL / Patroni: `ssl = on`, `ssl_cert_file`, `ssl_key_file` (the key must belong to `postgres` and be 0600; Patroni takes the same keys
  in its `postgresql.parameters`). Then `hostssl` lines in `pg_hba.conf` if you want to refuse plain connections.

## 7. Renewing

```bash
cloudx-manage tls status                                              # on each node: how many days are left
cloudx-manage tls issue --dir ~/cloudx-ca --name ctl01 --ip ... --force   # on the CA machine, same names as before
# copy the new .crt and .key to the node, then:
sudo systemctl reload nginx && sudo systemctl try-restart cloudx-dashboard cloudx-object-store-api
```

Renew one node at a time; the others keep serving.
