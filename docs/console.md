# Console

Serial console. The command runs the local `virsh` against the local libvirt (`qemu:///system`), so run it on the compute node that hosts the server:

```bash
cloudx server console vm1
```

Exit `virsh console` with `Ctrl+]`.

Console metadata, including the browser link:

```bash
cloudx server console-url vm1
```

The answer holds the `virsh` command, the VNC port libvirt assigned (`vnc`) and `novnc_url`, a link to the browser console. `novnc_url` is `null` when the compute worker could not say where the console is (the worker did not answer, or the guest has no VNC port).

## How the browser console works

Every compute node runs its own noVNC proxy: the unit `cloudx-novnc-proxy` starts `websockify` on port 6080 and serves the noVNC web client from `/usr/share/novnc`. The guest's VNC server stays bound to `127.0.0.1` on the node; only the proxy is reachable from outside.

`GET /servers/{ref}/console-url` and `POST /servers/{ref}/remote-consoles` (the second one needs the server to be `ACTIVE`) return a link of this form:

```
http://<console_proxy_host>:6080/vnc.html?autoconnect=1&path=websockify%3Ftoken=<token>
```

1. compute-api asks the compute worker of the server's node for the VNC port and for that node's name and proxy address.
2. compute-api signs a token (JWT, HS256, with a key derived from `auth_secret_key`, so a console token is never accepted as a login token and the other way round) that says: console, this server, this node, this VNC port and the libvirt domain that owns it. It is valid for 300 seconds.
3. The browser opens the link on the compute node, and noVNC connects to the proxy with the token.
4. The proxy checks the signature, the expiry and that the token names its own node (`COMPUTE_HOST`), then connects to `127.0.0.1:<port>`. A token for another node, an expired one or an ordinary login token is refused. It then asks libvirt whether the token's domain still has its VNC graphics on the token's port, and refuses the token if not.

A console token is bound to the VM's libvirt domain and port. It stops working when the VM stops or is deleted, or when its VNC port changes (libvirt reuses a freed port for another VM, and the old link must not open that one), even within the 300 seconds. Reload the page for a new link.

The token is checked when the connection is opened. A console page that stays open for more than 5 minutes before it connects has to be reloaded to get a new link.

The link is plain `http`. The proxy has no TLS.

### What a compute node needs

- The `novnc` apt package. The `cloudx-compute-worker` package depends on it, so nothing extra is needed on a node installed from the `.deb` packages ([deb-install.md](deb-install.md)). On a node installed from the tarball, run `sudo apt install novnc` ([tarball-install.md](tarball-install.md)). The unit has `ConditionPathExists=/usr/share/novnc`: without the package it is skipped without an error, and nothing listens on port 6080.
- `websockify` in `/opt/cloudx/venv` (part of the package venv; `install-systemd.sh` and `requirements.txt` install it for the tarball).
- In the `.deb` packages the shipped `cloudx-compute-worker.service` has `Wants=cloudx-novnc-proxy.service`, so the proxy starts when the worker starts, and the proxy unit has `PartOf=cloudx-compute-worker.service`, so it restarts and stops together with the worker (an upgrade or a changed `auth_secret_key` followed by a worker restart therefore reloads the proxy too); the package ships the proxy unit but does not enable it on its own. On a tarball node the unit in [tarball-install.md](tarball-install.md) section 4.4 has the same line and its start command enables the proxy; a worker unit written by hand without them leaves nothing listening on port 6080.
- Port 6080/tcp reachable from the browsers of your users, on every compute node.
- The same `auth_secret_key` as the control plane (it comes with the `/etc/cloudx/cloudx.conf` copied from the controller).
- The same `compute_host` as the compute worker. The proxy reads `/etc/cloudx/compute-worker/compute-worker.conf` like the worker does and falls back to `NODE_NAME` and then `cloudx-compute-01`, the same chain as the worker. If you set `COMPUTE_HOST` as an `Environment=` line in the worker's unit (the tarball layout), set it for `cloudx-novnc-proxy` too (`sudo systemctl edit cloudx-novnc-proxy`), or the proxy refuses every token.

### `console_proxy_host`

The link points at the address a browser uses to reach port 6080 on the node. By default that is the node's `COMPUTE_HOST`, which is often a short name that your users' browsers cannot resolve. Set the reachable name or IP in `/etc/cloudx/compute-worker/compute-worker.conf` on each compute node:

```ini
[DEFAULT]
console_proxy_host = 203.0.113.10
```

Restart the worker (`sudo systemctl restart cloudx-compute-worker`); the worker reports this address to compute-api, and the proxy does not read it. `etc/cloudx/cloudx.conf.sample` has the line. The old `NOVNC_BASE_URL` setting no longer exists and is not read.

### Serving the console over https

The proxy serves plain http unless you give it a certificate. The link carries the console token in its address, so over http the token crosses the network in the clear (it is valid for 300 seconds and for one server). To serve https, set both in `/etc/cloudx/compute-worker/compute-worker.conf` on each compute node:

```ini
[DEFAULT]
console_proxy_host = console-1.example.com
console_proxy_cert = /etc/cloudx/tls/console.crt
console_proxy_key  = /etc/cloudx/tls/console.key
```

then `sudo systemctl restart cloudx-compute-worker` (the proxy restarts with it).

- Set both or neither. With both set the proxy accepts **https only** on port 6080, and the console link starts with `https://`. With neither it serves http as before.
- The files must be readable by root (the proxy runs as root). Put the certificate chain in the certificate file. If one setting is missing or a file cannot be read, the proxy does not start and says why: `journalctl -u cloudx-novnc-proxy`. It does not fall back to http, because the link would say https.
- The certificate has to cover `console_proxy_host`. Use a certificate that your users' browsers already trust (your own CA, or one from a public CA such as Let's Encrypt). CloudX does not create one. With a self-signed certificate the browser will not open the console inside the dashboard page and shows nothing: open `https://<console_proxy_host>:6080` once in the same browser and accept the certificate, then try the console again.
- Every compute node needs its own certificate for its own `console_proxy_host`, or one wildcard certificate if the names allow it. The nodes do not share a console address (see the limits in `feature-comparison.md`).
- The dashboard and the other APIs are still plain http; this only protects the console proxy.

### One address for all consoles: through the dashboard

By default the link points at port 6080 of the server's own compute node, so a browser has to reach every compute node. To expose only
the dashboard, set the address of the dashboard as your users' browsers reach it in `/etc/cloudx/compute-api/compute-api.conf`:

```ini
[DEFAULT]
console_base_url = https://dashboard.example.com:8080
```

Restart `cloudx-compute-api`. The link then looks like `https://dashboard.example.com:8080/console/<token>/vnc.html?autoconnect=1&path=console/<token>/websockify`.

- compute-api puts the address of the node's proxy (`console_proxy_host`, port 6080, `https` when the node has a certificate) in the signed token.
  The dashboard accepts only a token that compute-api signed and that has not expired (300 seconds), reads that address from it, fetches the
  noVNC page and files from the node, and pipes the WebSocket to the node's `websockify` with the same token. The browser never talks to the node.
- The node's proxy still checks the token (node, VNC port, libvirt domain), so the dashboard is a route to it and not a way around it.
  The token is in the address, as with the link to the node: serve the dashboard over https if the browsers are not on a trusted network.
- The dashboard host must reach port 6080 of every compute node, and `console_proxy_host` of each node has to be an address the dashboard host
  can reach (it need not be reachable by browsers any more). If a node has a certificate, it must be one the dashboard host trusts.
- The dashboard page of a server (Connect, and the Console tab) uses the same link, so with the setting set it works with only the dashboard open.
- Unset, the link is the node's own, as before. A link made before the setting changed keeps working until it expires.
- Lab run (2026-12-01, 8-node lab, 1.0.20 packages): through the dashboard on the VIP, the noVNC page and its files came from the node, a forged token got 403, and the WebSocket delivered the guest's `RFB 003.008` greeting, also for a server after a live migration (the new link names the new node). The nodes had `console_proxy_host` set to their IP because the controllers cannot resolve the node names. A real browser (the dashboard's Connect button and a reload of the console page) showed the guest's screen through the dashboard. Second run, same day: with the node proxy on https (a throwaway CA, `console_proxy_cert`/`console_proxy_key` on the node) and the CA not trusted by the dashboard, the page and the WebSocket failed (502, close) and only the dashboard log said `CERTIFICATE_VERIFY_FAILED`; with the CA given to the dashboard through `SSL_CERT_FILE` the page was 200 and the WebSocket delivered `RFB 003.008`. With the node's proxy stopped, the page was a 502 ("the console proxy of the server's node did not answer") and the WebSocket closed cleanly; it worked again after the proxy was started.

## Web console (Dashboard)

1. Open the CloudX Dashboard at `http://localhost:8080`.
2. Navigate to **Compute > Instances** and click **Connect** on any ACTIVE instance (or open `/console/:id`).
3. The noVNC client opens inside the page, loaded from port 6080 of the server's compute node. The browser of the person using the dashboard must reach that port, unless `console_base_url` is set: then it is loaded through the dashboard (see above).

## Troubleshooting

| What you see | Cause |
|---|---|
| The console page shows an error about the server state (HTTP 409) | `remote-consoles` needs the server to be `ACTIVE`. |
| The console page says "Console URL not available" | The compute worker did not return a VNC port, so the link is `null` (also `novnc_url` in `cloudx server console-url`). Check that the worker runs on the server's node. |
| The browser cannot connect to `<host>:6080` (connection refused or time-out) | The proxy is not running (`systemctl status cloudx-novnc-proxy`; with `/usr/share/novnc` missing the unit is skipped), or a firewall blocks port 6080, or `console_proxy_host` names an address the browser cannot reach. |
| The noVNC page loads and then cannot connect | The token expired (reload the page for a new link), or the proxy rejected it: `compute_host` or `auth_secret_key` on the node differs from what compute-api and the worker use. Every refusal is logged by the proxy with its reason (never the token): `journalctl -u cloudx-novnc-proxy`. Typical reasons: `invalid console token` (wrong key or expired), `token is for another host`, `domain ... no longer owns VNC port` (the VM stopped or got another port: reload for a new link). |
| The link has a node name that does not resolve | `console_proxy_host` is not set on that node. |
