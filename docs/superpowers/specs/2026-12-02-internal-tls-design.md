# Internal TLS between services

Status: draft for Sandy's approval (2026-12-02). Nothing is built yet.

## Intent

Today every CloudX hop is plain: the CLI and dashboard to the APIs, service to service (`AUTH_API_URL` and the catalog), workers to RabbitMQ, services to PostgreSQL. Tokens, application credentials, volume keys and TOTP codes cross the management network readable. `docs/deb-install.md` says "TLS … not available yet" and `docs/feature-comparison.md` lists "Internal TLS between services" as missing.

Sandy approved the scope below ("ya sudah sesuai"). Sandy did not name a threat; the working assumption (mine) is a management network that other machines or people share, where the goal is confidentiality and server authenticity for the control plane, not compliance paperwork.

## Goals

- HTTPS on every API port of a deb install, with one internal CA that every client trusts and verifies (no `verify=False` anywhere).
- Opt-in per node, off by default, switchable both ways without reinstalling. A lab that does nothing keeps working exactly as today.
- A built-in way to create the CA and the node certificates and to renew them (`cloudx-manage tls ...`), so TLS does not depend on the admin knowing openssl.
- Works with the HA layout (clients on `VIP:port` through HAProxy, three controllers).
- Client-side support for `amqps` (RabbitMQ) and PostgreSQL `sslmode=verify-full`, with a tested way to switch them on and a guide for the server side.

## Non-goals

- mTLS (client certificates) between services. Tokens already authenticate callers.
- Certificates from a public CA or ACME. An admin can drop their own `node.crt` and `node.key` in the same place; nothing is issued for them.
- TLS on libvirt (ssh is used), OVN, Ceph, MinIO, memcached, or the guest-facing metadata service (link-local, plain by design).
- Running the RabbitMQ and PostgreSQL servers' TLS for the admin: they are distro packages, so the server side is a guide, not code.
- Zero API downtime while switching. Running VMs are not affected (the data plane does not use the APIs), but the control plane has a short window (see Switching).

Anti-goal: a design where turning TLS on silently weakens verification, or where one expired certificate takes the control plane down without warning (`tls status` reports expiry; see below).

## Approaches considered

1. **TLS in nginx, one CA bundle for the clients (chosen).** The APIs already sit behind nginx on a unix socket, so TLS terminates there and the Python code does not change. Clients trust the CA through the standard `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` variables, which `httpx`, `requests` and the stdlib `ssl` honour, set once in `shared/config.py`. No change in the ~30 modules that make calls.
2. TLS inside every service (gunicorn `--certfile`). Duplicates what nginx does, needs a key readable by 30 service users, and still needs the client part. Kept only for the four `direct` services that have no nginx.
3. A sidecar or mesh (stunnel, envoy). One more moving part per node and nothing the deb layout can lean on.

## Design

**PKI** (`cloudx-manage tls`, in `cloudx-common`, uses the `cryptography` package that is already a dependency):
- `tls init-ca --dir D`: ECDSA P-256 CA, 10 years, `ca.key` mode 0600. The CA key stays on the admin's machine and never goes to a node.
- `tls issue --dir D --name ctl01 --ip 172.20.0.171 --ip 172.20.0.170 --dns ctl01 --dns auth-api ...`: server certificate, default 365 days, SANs exactly as listed (the VIP and every address or name a client uses to reach that node). Writes `D/ctl01.crt` and `D/ctl01.key`. `--haproxy-pem` also writes the combined file HAProxy wants.
- `tls bundle`: writes `ca-bundle.pem` = the system CA list + the internal CA, so calls to public hosts (image downloads from a URL) keep verifying.
- `tls status`: for the files in `/etc/cloudx/tls/`, subject, SANs, expiry, whether the key matches, and whether TLS is enabled on this node; exit code 1 under 30 days to expiry.

**On a node** (`/etc/cloudx/tls/`, directory 0750 root:cloudx): `ca.crt`, `ca-bundle.pem`, `node.crt`, `node.key` (0640 root:cloudx), copied there by the admin (`scp`).

**Client trust.** `load_service_config` exports `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` pointing at `ca-bundle.pem` when that file exists and the variable is not already set. The CLI reads `CLOUDX_CA_FILE` (env, or `ca_file` in `~/.cloudx/config`) for its `requests` calls. Catalog URLs are already built from the `*_api_url` conf keys, so changing them to `https://` and running `cloudx-manage catalog sync` moves every client.

**nginx switch.** `render_nginx` stops writing `listen N;` and writes `include /etc/cloudx/tls/listen/<name>.inc;` plus `proxy_set_header X-Forwarded-Proto $scheme;`. Each API package's postinst creates that include as `listen N;` if it does not exist (so it is not a conffile and upgrades never prompt). `cloudx-manage tls enable` rewrites every include to `listen N ssl; ssl_certificate /etc/cloudx/tls/node.crt; ssl_certificate_key /etc/cloudx/tls/node.key; ssl_protocols TLSv1.2 TLSv1.3;`, runs `nginx -t`, and reloads; on a failing test it restores the old includes and reloads nothing. `tls disable` writes the plain lines back. A snippet from an older package without the include is reported by name and left alone.

**Direct services.** `run_api` adds `--certfile` and `--keyfile` for the `direct` frontends that serve people or other services (dashboard, object-store-api) when `tls enable` has been run (marker `/etc/cloudx/tls/enabled`). The metadata services stay plain.

**HA.** HAProxy's `mode http` listeners become `bind VIP:port ssl crt /etc/cloudx/tls/haproxy.pem` with `server ctlNN ADDR:port check check-ssl ssl verify required ca-file /etc/cloudx/tls/ca.crt` (the `GET /health` check keeps working). The PostgreSQL and RabbitMQ listeners are `mode tcp`, so TLS passes through untouched; their certificates need the VIP in the SAN. Written into `docs/tutorials/ha-control-plane.md` section 3.5.

**AMQP and PostgreSQL.** `rabbitmq_url=amqps://...` (pika builds `ssl.create_default_context()` for it, which reads `SSL_CERT_FILE`, so the exported bundle is all it needs; pika's URL does not accept a `cafile` parameter, which an earlier draft of this design assumed) and `database url=...?sslmode=verify-full` (libpq reads `PGSSLROOTCERT`, exported the same way). Tests do a real handshake with pika's context and check the URLs reach SQLAlchemy intact; a guide covers `listeners.ssl.default` in RabbitMQ and `ssl = on` in PostgreSQL/Patroni.

**Switching on a cluster** (documented as a short maintenance window; VMs keep running): issue and copy certificates; run `tls bundle` everywhere (harmless on its own); `tls enable` on all nodes and switch HAProxy; change the `*_api_url` keys to `https://`, `catalog sync`, restart the services; point CLI users at the CA. Switching HAProxy first (the VIP listener on TLS while backends stay plain) is a documented intermediate step for people who want to move clients before the nodes.

## Tests

Unit: PKI (chain verifies with `cryptography`, SANs, key mode, key/cert match, bundle holds system CAs and the internal one, expiry exit code); `render_nginx` output and the postinst text; `tls enable/disable` on a temporary tree with a fake `nginx` (rewrite, rollback on a failed `-t`); `gunicorn_argv` with TLS; the env export precedence in `load_service_config`; CLI `ca_file`; amqps and `sslmode` URLs. One real-socket test: a stdlib TLS server with a `tls issue` certificate, called with `httpx` and `requests` through the exported variables, and a wrong CA must fail.
Lab (needs Sandy's go-ahead, because it changes the running cloud): full switch on the 8-node lab, `cloudx` commands from a workstation with the CA, VM create/delete, a controller power-off through the VIP, and the way back with `tls disable`.

## Left to the builder

File names inside `/etc/cloudx/tls/`, exact nginx hardening lines (ciphers, HSTS off), the `tls issue` argument spelling, which counts as "serving people" among the `direct` services, and the wording of the guides.

## My calls (please check these)

- Command lives in `cloudx-manage tls`, not a new binary.
- ECDSA P-256, 365-day node certificates, 10-year CA.
- Not zero-downtime for the API plane when switching.
- Metadata services excluded; dashboard and object-store included.
- CA key never on a node.
