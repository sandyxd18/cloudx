# Internal TLS Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** HTTPS on every API port of a deb install with one internal CA, switchable per node, with a built-in way to make and check the certificates.

**Architecture:** TLS ends in nginx (the APIs already sit behind it on unix sockets); clients trust the CA through `SSL_CERT_FILE` / `REQUESTS_CA_BUNDLE`, set once in `shared/config.py` and once in the CLI. A small switch (`cloudx-manage tls enable|disable`) rewrites per-service `listen` include files. The four `direct` services get gunicorn cert flags. AMQP and PostgreSQL need only client URL support plus a guide.

**Tech Stack:** Python 3.12, `cryptography`, argparse (`cloudx-manage`), nginx, gunicorn, pytest.

**Spec:** `docs/superpowers/specs/2026-12-02-internal-tls-design.md`

## Global Constraints

- Off by default. A node that never runs `tls enable` behaves exactly as before (plain `listen N;`).
- Files on a node live in `/etc/cloudx/tls/`: `ca.crt`, `ca-bundle.pem`, `node.crt`, `node.key` (0640 root:cloudx), marker `enabled`, includes in `listen/<unit-name>.inc`.
- CA key mode 0600 and never written to `/etc/cloudx`. ECDSA P-256; CA 3650 days, node certificate 365 days by default.
- `tls status` exits 1 when a certificate expires in under 30 days or its key does not match.
- No `verify=False` anywhere. The bundle is the system CA list plus the internal CA.
- Docs are English. Commits end with the two attribution lines from the session reminder. Add files by explicit path, never `git add -A` (this repo has many untracked files on purpose).
- Test runner: `~/.cache/cloudx-test-venv/bin/python -m pytest`. CI lint: `ruff check services cli tests --select F401,F811,F821,F841 --exclude "node_modules,migrations/versions"`.

## Review Focus

- A failing `nginx -t` after `tls enable` must leave nginx serving the old config and the include files as they were (Task 3 test).
- A package installed after `tls enable` (new API package) must come up on TLS, not plain (Task 3 postinst test).
- `ca-bundle.pem` must still verify a public site: it holds the system CAs, not only the internal one (Task 1 test).
- A wrong CA must fail verification for both `httpx` and `requests` (Task 2 real-socket test).
- `tls issue` must refuse to overwrite an existing certificate or CA key without `--force` (Task 1 test).

---

### Task 1: PKI library and `cloudx-manage tls init-ca|issue|bundle|status`

**Files:**
- Create: `services/shared/tls_pki.py`
- Modify: `services/shared/manage.py` (add the `tls` group)
- Test: `tests/shared/test_tls_pki.py`

**Interfaces:**
- Produces:
  - `init_ca(dir: Path, days: int = 3650, force: bool = False) -> None` writes `ca.crt` (0644) and `ca.key` (0600); raises `FileExistsError` if either exists and not `force`.
  - `issue(dir: Path, name: str, ips: list[str], dns: list[str], days: int = 365, haproxy_pem: bool = False, force: bool = False) -> list[Path]` signs with `dir/ca.key`; CN is `name`; SANs are `name` plus every given dns name and ip; writes `<name>.crt`, `<name>.key` (0600) and, with `haproxy_pem`, `<name>.pem` (cert + CA + key). Raises `ValueError` for an invalid IP, `FileExistsError` without `force`, `FileNotFoundError` if the CA is missing.
  - `make_bundle(ca_crt: Path, out: Path, system_bundle: Path | None = None) -> None` writes system bundle text followed by the CA; default system bundle is `ssl.get_default_verify_paths().cafile` or `/etc/ssl/certs/ca-certificates.crt`.
  - `status(tls_dir: Path, now: datetime | None = None, warn_days: int = 30) -> tuple[list[str], int]` one line per `ca.crt` / `node.crt` found (subject, SANs, expiry, `key matches`/`KEY DOES NOT MATCH`, `bundle: present|missing`, `enabled: yes|no`) and the exit code.

- [ ] **Step 1: Write the failing tests** in `tests/shared/test_tls_pki.py`: a CA made by `init_ca` has a 0600 key; a leaf from `issue(..., name="ctl01", ips=["172.20.0.170"], dns=["auth-api"])` verifies against the CA with `cryptography` (`x509.verification` or `public_key.verify`), its SAN set is exactly `{ctl01, auth-api, 172.20.0.170}`, its key is 0600 and matches; `init_ca`/`issue` twice raises `FileExistsError` and succeeds with `force=True`; `issue` with `ips=["not-an-ip"]` raises `ValueError`; `issue` without a CA raises `FileNotFoundError`; `haproxy_pem` file contains a certificate, the CA and a private key; `make_bundle` with a fake system bundle holding a known PEM produces a file containing both that PEM and the CA; `status` returns exit 0 for a fresh pair and 1 when `now` is 340 days later (certificate has under 30 days) and when `node.key` belongs to another certificate.
- [ ] **Step 2: Run** `pytest tests/shared/test_tls_pki.py -q`. Expected: FAIL (module missing).
- [ ] **Step 3: Implement `services/shared/tls_pki.py`** with the signatures above using `cryptography.x509`, `ec.SECP256R1`, SHA-256; serial numbers `x509.random_serial_number()`; `os.open(..., 0o600)` for keys so a key is never briefly world readable.
- [ ] **Step 4: Add the `tls` group to `manage.py`** (`init-ca --dir`, `issue --dir --name --ip (repeatable) --dns (repeatable) --days --haproxy-pem --force`, `bundle --ca --out`, `status --dir` defaulting to `/etc/cloudx/tls`). Add a test in the same file that calls `manage.main(["tls", "init-ca", "--dir", str(tmp_path)])` then `issue` then `status --dir` and checks the return codes 0, 0, 0.
- [ ] **Step 5: Run** the file and `pytest tests/shared -q`. Expected: PASS.
- [ ] **Step 6: Commit** `feat(tls): internal CA and node certificates with cloudx-manage tls` (add `services/shared/tls_pki.py services/shared/manage.py tests/shared/test_tls_pki.py` by path).

---

### Task 2: Clients trust the internal CA

**Files:**
- Modify: `services/shared/config.py` (`load_service_config`), `cli/cloudx_cli/common.py` (and `main.py` if the call must come at start-up)
- Test: `tests/shared/test_config_tls.py`, `tests/cli/test_ca_file.py`, `tests/shared/test_tls_clients.py`

**Interfaces:**
- Consumes: `make_bundle`, `issue`, `init_ca` from Task 1 (tests only).
- Produces:
  - `shared.config.TLS_BUNDLE = ETC_CLOUDX_DIR / "tls" / "ca-bundle.pem"`; `load_service_config` exports `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` to that path when the file exists and the variable is unset (an existing value is kept). `auto_env=False` exports nothing.
  - `cloudx_cli.common.apply_ca_file() -> None`: reads `CLOUDX_CA_FILE` from the environment, else `ca_file` from `~/.cloudx/config` (`[default]` section, same file the other settings use); when set, exports `REQUESTS_CA_BUNDLE` unless it is already set; called once at start-up of the CLI.

- [ ] **Step 1: Write the failing tests.** `test_config_tls.py`: with `ETC_CLOUDX_DIR` monkeypatched to a temp dir holding `tls/ca-bundle.pem`, both variables are set to it; unset when the file is absent; a pre-set `SSL_CERT_FILE` is not overwritten; `auto_env=False` leaves the environment alone. `test_ca_file.py`: env `CLOUDX_CA_FILE` and the `ca_file` key each set `REQUESTS_CA_BUNDLE`; nothing set means no change; an existing `REQUESTS_CA_BUNDLE` wins. `test_tls_clients.py`: start a stdlib `ssl` HTTP server on `127.0.0.1` with a leaf from `issue(name="localhost", ips=["127.0.0.1"], dns=[])`; with `SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` pointing at `make_bundle(...)` output, `httpx.get` and `requests.get` both succeed; with a bundle made from a second, unrelated CA both raise an SSL verification error.
- [ ] **Step 2: Run** the three files. Expected: FAIL.
- [ ] **Step 3: Implement** the two functions as specified (in `load_service_config` after the files are read, before returning).
- [ ] **Step 4: Run** `pytest tests/shared tests/cli -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(tls): services and the CLI trust the internal CA`.

---

### Task 3: nginx switch (`render_nginx`, postinst, `tls enable|disable`)

**Files:**
- Modify: `scripts/cloudx_deb/render.py` (`render_nginx`), `scripts/cloudx_deb/build.py` (`_nginx_postinst`), `services/shared/manage.py`
- Create: `services/shared/tls_switch.py`
- Test: `tests/packaging/test_render.py`, `tests/packaging/test_build.py`, `tests/shared/test_tls_switch.py`

**Interfaces:**
- Consumes: nothing from earlier tasks except the `tls` group in `manage.py`.
- Produces:
  - `render_nginx(u)` output has `include /etc/cloudx/tls/listen/<name>.inc;` where `listen {port};` was, plus `proxy_set_header X-Forwarded-Proto $scheme;`; nothing else changes.
  - `tls_switch.TLS_DIR = Path("/etc/cloudx/tls")`.
  - `enable(tls_dir: Path = TLS_DIR, conf_dir: Path = Path("/etc/nginx/conf.d"), run=subprocess.run) -> list[str]` and `disable(...)` with the same parameters: for each `tls_dir/listen/*.inc` rewrite as below, `run(["nginx", "-t"])`, on success `run(["systemctl", "reload", "nginx"])`; on a failing `-t` restore every include to its previous text, reload nothing, raise `RuntimeError` with nginx's message. Returns one line per file changed. `enable` requires `node.crt` and `node.key` in `tls_dir` (else `FileNotFoundError`) and writes the marker `tls_dir/enabled`; `disable` removes it. A `conf_dir/cloudx-*.conf` snippet that does not contain `include .../listen/<name>.inc;` is returned as a `skipped: <file> (old snippet, reinstall the package)` line.
  - TLS include text: `listen {port} ssl;\nssl_certificate {tls_dir}/node.crt;\nssl_certificate_key {tls_dir}/node.key;\nssl_protocols TLSv1.2 TLSv1.3;\n`; plain text: `listen {port};\n`. The port is read from the existing include (`listen\s+(\d+)`).
  - `_nginx_postinst()` text, before its `nginx -t`: creates `/etc/cloudx/tls/listen`, writes `listen <port>;` to `<name>.inc` if the file does not exist, and when `/etc/cloudx/tls/enabled` exists runs `/usr/bin/cloudx-manage tls enable` (a failure is a warning, never a failed install). The postinst is generated per package, so the port and name are baked in.

- [ ] **Step 1: Write the failing tests.** `test_render.py`: the snippet of an nginx unit contains the include line and the `X-Forwarded-Proto` header and no `listen ` line; the streaming variant keeps its extra lines. `test_build.py`: a built nginx package's postinst contains the include path of its unit, the `listen <port>;` default and the `tls enable` call guarded by the marker. `test_tls_switch.py` on a temp tree with two includes and a fake `run` that records calls: `enable` rewrites both to the TLS text with ports kept, writes the marker, runs `nginx -t` before `systemctl reload nginx`; `disable` reverses it and removes the marker; a fake `run` whose `nginx -t` fails leaves both includes byte-identical to before, the marker unchanged, no reload, and raises `RuntimeError`; `enable` without `node.key` raises `FileNotFoundError` and changes nothing; running `enable` twice is the same as once; an old snippet is reported as skipped.
- [ ] **Step 2: Run** the three files. Expected: FAIL.
- [ ] **Step 3: Implement** `render_nginx`, `_nginx_postinst` and `tls_switch.py`; add `tls enable` / `tls disable` to `manage.py` (print the returned lines; a `RuntimeError` is `sys.exit(message)`).
- [ ] **Step 4: Run** `pytest tests/packaging tests/shared -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(tls): nginx listen switch and cloudx-manage tls enable/disable`.

---

### Task 4: Direct services serve TLS

**Files:**
- Modify: `services/shared/launcher.py` (`gunicorn_argv`, `run_api`)
- Test: `tests/shared/test_launcher.py`

**Interfaces:**
- Consumes: the marker `/etc/cloudx/tls/enabled` and `node.crt` / `node.key` from Task 3.
- Produces: `gunicorn_argv(app_dir, bind, workers, frontend, tls: tuple[str, str] | None = None)` appends `--certfile CRT --keyfile KEY` when `tls` is given and `frontend == "direct"`; for `nginx` it is ignored. `run_api` passes `tls=(crt, key)` for the dashboard and `object-store-api` only when the marker exists (the metadata services never get it).

- [ ] **Step 1: Write the failing tests:** `gunicorn_argv(..., "direct", tls=("a.crt","a.key"))` contains `--certfile a.crt --keyfile a.key`; with `frontend="nginx"` it does not; with `tls=None` the output equals the old output; `run_api` for `metadata-api` with the marker present passes no cert flags (monkeypatch `os.execv`).
- [ ] **Step 2: Run** `pytest tests/shared/test_launcher.py -q`. Expected: FAIL.
- [ ] **Step 3: Implement.** The set of services that take TLS is a module constant `TLS_DIRECT = {"dashboard", "object-store-api"}`.
- [ ] **Step 4: Run** `pytest tests/shared -q`. Expected: PASS.
- [ ] **Step 5: Commit** `feat(tls): dashboard and object-store serve TLS when the node has it on`.

---

### Task 5: AMQP and PostgreSQL URLs, and the guide

**Files:**
- Create: `docs/internal-tls.md`
- Modify: `docs/deb-install.md` (the "TLS and path routing" row), `docs/feature-comparison.md` (the "Internal TLS between services" row), `docs/tutorials/ha-control-plane.md` (section 3.5)
- Test: `tests/shared/test_tls_urls.py`

**Interfaces:**
- Consumes: nothing new; documents Tasks 1-4.

- [ ] **Step 1: Write the failing/pinning tests** in `tests/shared/test_tls_urls.py`: `pika.URLParameters("amqps://u:p@vip:5671/%2F?cafile=/etc/cloudx/tls/ca.crt&server_hostname=vip")` gives `ssl_options` with that hostname (so the URL form the guide shows really turns TLS on); `sqlalchemy.engine.make_url("postgresql+psycopg://u:p@vip/db?sslmode=verify-full&sslrootcert=/etc/cloudx/tls/ca.crt").query` keeps both keys; `shared.db`'s URL builder (read it first) does not drop a query string.
- [ ] **Step 2: Run** it. Expected: PASS for the library facts; if `shared.db` drops the query string the test for it FAILS: fix `shared.db` minimally, then PASS.
- [ ] **Step 3: Write `docs/internal-tls.md`:** what it covers and does not; making the CA and certificates (`tls init-ca`, `tls issue` with the VIP and each controller, `--haproxy-pem`); copying the files; the switching order from the spec; HAProxy lines for section 3.5; RabbitMQ (`listeners.ssl.default`, `ssl_options.cacertfile/certfile/keyfile`) and PostgreSQL/Patroni (`ssl = on`, `ssl_cert_file`, `ssl_key_file`) server settings; renewing (`tls issue --force`, copy, `tls status`, reload nginx); the way back (`tls disable`, URLs to `http://`, `catalog sync`). Update the three other docs with a link.
- [ ] **Step 4: Run** `pytest tests/docs -q` (the docs command check) and the CI lint command. Expected: PASS.
- [ ] **Step 5: Commit** `docs(tls): guide to internal TLS`.

---

### Task 6: Whole-suite check and lab run

- [ ] **Step 1:** run the CI lint and `pytest -q` from a clean `git worktree` of the branch; record the pass count.
- [ ] **Step 2:** build the debs (`scripts/build-deb.sh` flow of earlier PRs) and ask Sandy for the go-ahead before touching the lab. With it: install on the 5 stack nodes, issue certificates for ctl01-03 (VIP 172.20.0.170 and each address in the SAN) and the comp nodes, follow `docs/internal-tls.md` end to end, then check `cloudx` from the workstation with the CA, server create and delete, `volume migrate`, a controller power-off through the VIP, and `tls disable` back to plain. Leave the lab on plain, 0 failed units, 4 original volumes.
- [ ] **Step 3:** open the PR (body ends with the attribution footer), watch CI, update memory and the logs.
