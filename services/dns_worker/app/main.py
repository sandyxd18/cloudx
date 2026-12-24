"""dns-worker: renders dns-api's state into two BIND instances and reloads them.

  auth      public zones, no recursion, answers on dns_public_address (one address or several: ns1, ns2 ...)
  resolver  every zone + forwarders for tenants, answers on dns_resolver_address
Both run from /var/lib/cloudx/dns/<role>/ (units cloudx-named-auth / cloudx-named-resolver). Several controllers can run it: all serve
the same zones, each on those of the addresses that it has (docs/dns.md). What one is enough for is done by the one that dns-api names.
ponytail: polls every 5s and rewrites only what changed; use `rndc addzone` if reloading all zones gets slow.
"""
from __future__ import annotations

from shared.config import load_service_config

load_service_config("dns-worker")

import logging
import os
import shutil
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import dns.exception
import dns.flags
import dns.message
import dns.query
import dns.rdatatype
import requests
from shared import catalog, dns_names, key_client, servers
from shared.dns_render import hostmaster_from_email, render_named_conf, render_zone
from shared.internal import internal_headers
from shared.proc import NOT_FOUND, run

from .files import make

log = logging.getLogger("dns-worker")
ROOT = Path(os.getenv("DNS_STATE_DIR", "/var/lib/cloudx/dns"))
INTERVAL = int(os.getenv("DNS_WORKER_INTERVAL", "5"))
SWEEP_INTERVAL = int(os.getenv("DNS_SWEEP_INTERVAL", "60"))
PROOF_INTERVAL = 20
PORTS = {"auth": 953, "resolver": 954}
CHECK_PORTS = {"auth": 5301, "resolver": 5302}   # on 127.0.0.1: also a host that has none of the addresses now must be ready
HOST = socket.gethostname()
FILES_INTERVAL = 2
_secrets: dict[str, str] = {}


def csv(name: str) -> list[str]:
    return [x.strip() for x in os.getenv(name, "").split(",") if x.strip()]


def role_cfg(role: str) -> dict:
    addrs = dns_names.public_addresses() if role == "auth" else [os.getenv("DNS_RESOLVER_ADDRESS", "").strip() or "172.20.0.118"]
    return {"root": str(ROOT / role), "addresses": addrs, "control_port": PORTS[role], "check_port": CHECK_PORTS[role],
            "forwarders": csv("DNS_UPSTREAM"), "clients": csv("DNS_RESOLVER_CLIENTS"), "rate_limit": os.getenv("DNS_RATE_LIMIT", "20")}


def ask_serial(role: str, name: str) -> int | None:
    """The version of a zone that a name server answers with; 0 when it does not have the zone, None when it does not answer."""
    q = dns.message.make_query(name, "SOA")
    q.flags &= ~dns.flags.RD
    try:
        r = dns.query.udp(q, "127.0.0.1", port=CHECK_PORTS[role], timeout=1)
    except (OSError, dns.exception.DNSException):
        return None
    found = [rd.serial for rrset in r.answer if rrset.rdtype == dns.rdatatype.SOA for rd in rrset]
    return found[0] if found and r.flags & dns.flags.AA else 0


def why(output: str, name: str) -> str:
    """The reason in what named-checkzone or named-checkconf says."""
    lines = [x.split(": ", 1)[1] if x.startswith(f"zone {name}/IN: ") else x for x in (output or "").splitlines()]
    lines = [x.replace(str(ROOT), "") for x in lines if x.strip() and "not loaded due to errors" not in x and "loading from master file" not in x]
    return "; ".join(lines)[:500] or "refused by the name server"


def secret(key_id: str) -> str:
    """A key of a secondary, from key-manager; asked once, so that name servers go on when it is away."""
    if key_id not in _secrets:
        _secrets[key_id] = key_client.fetch_passphrase(key_id)
    return _secrets[key_id]


def text_of(z: dict, name_servers: list[str], old: str) -> str:
    """What goes into the file of a zone. `old`: what is there."""
    if not z.get("file"):
        if z.get("type") == "secondary":
            raise LookupError("there is no copy of it")
        return render_zone(z, z["recordsets"], name_servers, hostmaster_from_email(z["email"]))
    head = f"; made by a worker, version {z['file']} {z.get('type')}\n"
    if old.startswith(head):
        return old
    r = requests.get(f"{catalog.url('dns').rstrip('/')}/internal/files/{z['id']}", headers=internal_headers(), timeout=30)
    r.raise_for_status()
    body = r.json()
    return f"; made by a worker, version {body['serial']} {z.get('type')}\n{body['content']}"


def sync(role: str, state: dict) -> tuple[bool, dict[str, str], str | None]:
    """Write conf and zone files for one role. Returns (changed, zones that BIND refuses with the reason, why it refuses the conf)."""
    cfg = role_cfg(role)
    root = Path(cfg["root"])
    (root / "zones").mkdir(parents=True, exist_ok=True)
    if not (root / "rndc.key").exists():
        run(["rndc-confgen", "-a", "-A", "hmac-sha256", "-k", "rndc-key", "-c", str(root / "rndc.key")], check=True, timeout=30)
    zones = [z for z in state["zones"] if role in roles_of(z)]
    changed, served, refused = False, set(), {}
    name_servers = [f"{n}." for n in state.get("name_servers") or [f"ns1.{state['base']}"]]
    for z in zones:
        f = root / "zones" / f"{z['name']}.zone"
        tmp = f.with_suffix(".tmp")
        try:
            old = f.read_text() if f.exists() else ""
            body = text_of(z, name_servers, old)
            if body != old:
                tmp.write_text(body)
                r = run(["named-checkzone", "-k", "ignore", "-i", "local", z["name"], str(tmp)], check=False, timeout=30)
                if r.returncode:
                    raise ValueError(why(r.stdout, z["name"]))
                tmp.replace(f)
                changed = True
        except LookupError:   # copied never, or too long ago
            continue
        except (ValueError, requests.RequestException) as exc:   # the version of before stays
            tmp.unlink(missing_ok=True)
            refused[z["name"]] = str(exc)[:500]
        if f.exists():
            served.add(z["name"])
    for old in (root / "zones").glob("*"):
        if old.name not in {f"{n}.zone" for n in served}:
            old.unlink()
            changed = True
    conf, bad_conf = root / "named.conf", None
    try:
        ready = [{**z, "keyed": [{**k, "secret": secret(k["secret_id"])} for k in z.get("keyed", [])] if role == "auth" else []} for z in zones if z["name"] in served]
        text = render_named_conf(role, ready, cfg)
    except RuntimeError as exc:
        text, bad_conf = None, f"the key of a secondary could not be read: {exc}"
    if text and (not conf.exists() or conf.read_text() != text):
        tmp = root / "named.conf.tmp"
        tmp.unlink(missing_ok=True)
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:   # it can have keys
            fh.write(text)
        r = run(["named-checkconf", str(tmp)], check=False, timeout=30)
        if r.returncode:
            bad_conf = f"the name server's configuration is refused: {why(r.stdout, '')}"
        else:
            tmp.replace(conf)
            changed = True
    if changed:
        shutil.chown(root, "bind", "bind")
        for p in root.rglob("*"):
            shutil.chown(p, "bind", "bind")
    return changed, refused, bad_conf


def roles_of(z: dict) -> list[str]:
    """Which name servers have a zone. All tenants ask the resolver: only names that are proven to be their zone's owner's."""
    return (["auth"] if z["scope"] != "internal" else []) + (["resolver"] if z.get("trusted", True) else [])


def reload(role: str) -> bool:
    root = ROOT / role
    r = run(["rndc", "-s", "127.0.0.1", "-p", str(PORTS[role]), "-k", str(root / "rndc.key"), "reload"], check=False, timeout=30)
    if r.returncode:  # named is not up yet (first start or crashed): let systemd bring it up with the new files
        r = run(["systemctl", "restart", f"cloudx-named-{role}"], check=False, timeout=60)
    return r.returncode == 0


SWEPT = ("floating_ip", "floating_ip_ptr", "load_balancer", "load_balancer_internal", "server", "port", "port_v6")  # buckets register on create/delete only


def sweep(want: list[dict], have: dict, keep_kinds=()) -> tuple[list[dict], list[str]]:
    """(records to register, owners to remove). `have` is dns-api's /internal/records "records" map.

    Owners of a kind in `keep_kinds` are never removed: their source could not be read, so "not wanted" means "unknown"."""
    todo = [w for w in want if (h := have.get(w["owner"])) is None or (h["fqdn"], h["records"]) != (w["fqdn"], w["records"])]
    wanted = {w["owner"] for w in want}
    return todo, [o for o in have if (kind := o.split(":")[0]) in SWEPT and kind not in keep_kinds and o not in wanted]


def port_records(ports: list[dict]) -> list[dict]:
    return [r for p in ports for r in dns_names.port_records(p)]


def _get(url: str, path: str) -> list:
    r = requests.get(f"{url}{path}", headers=internal_headers(), timeout=20)
    r.raise_for_status()
    body = r.json()
    return next(iter(body.values())) if isinstance(body, dict) else body


def project_labels(names: dict[str, str]) -> dict[str, str]:
    """The name of each project in internal names. `names`: id -> name, the oldest project first: of two that come out the same,
    the older keeps the short one."""
    out: dict[str, str] = {}
    taken = set()
    for pid, name in names.items():
        label = dns_names.slug(name)
        if label in taken:
            label = f"{label[:33].rstrip('-')}-{pid[:6]}"
        out[pid] = label if label not in taken else pid
        taken.add(out[pid])
    return out


def collect_want(unavailable: set | None = None, reverse: list[str] = ()) -> list[dict]:
    """Names every floating IP, load balancer and server should have. The load balancer API is optional (a trimmed
    install does not run it): when it is not in the catalog or does not answer, its kinds are added to `unavailable`
    and skipped instead of failing the whole sweep. `reverse`: the reverse zones that take the names of floating IPs."""
    base = dns_names.base()
    auth = os.getenv("AUTH_API_URL", "http://127.0.0.1:8005").rstrip("/")
    networking, compute = (catalog.url(s).rstrip("/") for s in ("network", "compute"))
    try:
        load_balancer = catalog.url("load-balancer").rstrip("/")
    except catalog.CatalogError as exc:
        log.info("sweep: no load balancer API in the catalog (%s), skipping load balancer names", exc)
        load_balancer = None
    r = requests.get(f"{auth}/internal/projects", headers=internal_headers(), timeout=20)
    r.raise_for_status()
    names = project_labels(r.json()["projects"])
    want = []
    for f in _get(networking, "/floating-ips"):
        want += dns_names.fip_records(f, base, reverse)
    want += port_records(_get(networking, "/ports"))
    try:
        lbs = _get(load_balancer, "/load-balancers") if load_balancer else None
    except requests.RequestException as exc:  # best-effort: the load balancer API is optional
        log.info("sweep: load balancer API unreachable (%s), skipping load balancer names", exc)
        lbs = None
    if lbs is None and unavailable is not None:
        unavailable.update(("load_balancer", "load_balancer_internal"))
    for lb in lbs or []:
        if not lb.get("vip_address") or lb.get("provisioning_status") == "PENDING_DELETE":
            continue   # it has no address yet, or not much longer
        pname = names.get(lb["project_id"], lb["project_id"])
        want.append({"owner": f"load_balancer_internal:{lb['id']}", "project_id": lb["project_id"], "scope": "internal", "type": "A",
                     "fqdn": dns_names.internal_fqdn(lb["name"], pname, base), "records": [lb["vip_address"]]})
        if lb.get("vip_floating_ip"):
            want.append({"owner": f"load_balancer:{lb['id']}", "project_id": lb["project_id"], "scope": "public", "type": "A",
                         "fqdn": dns_names.lb_fqdn(lb["name"], lb["id"], base), "records": [lb["vip_floating_ip"]]})
    for s in servers.all_servers(compute, timeout=20):
        if s.get("ip_address") and s.get("status") != "DELETED":
            pname = names.get(s["project_id"], s["project_id"])
            want.append({"owner": f"server:{s['id']}", "project_id": s["project_id"], "scope": "internal", "type": "A",
                         "fqdn": dns_names.internal_fqdn(s["name"], pname, base), "records": [s["ip_address"]]})
    return want


def run_sweep() -> None:
    api = catalog.url("dns").rstrip("/")
    known = requests.get(f"{api}/internal/records", params={"host": HOST}, headers=internal_headers(), timeout=10).json()
    if not known.get("leads", True):
        return
    have = known["records"]
    unavailable: set = set()
    todo, gone = sweep(collect_want(unavailable, known.get("reverse", [])), have, keep_kinds=unavailable)
    for w in todo:
        r = requests.post(f"{api}/internal/records", json=w, headers=internal_headers(), timeout=10)
        if r.status_code >= 400:
            # a port whose project has no such zone, or a name that somebody wrote themself, is not a fault of the platform
            quiet = w["scope"] in ("user", "reverse") and r.status_code in (404, 409)
            log.log(logging.DEBUG if quiet else logging.WARNING, "sweep register %s: %s %s", w["owner"], r.status_code, r.text[:120])
    for o in gone:
        requests.delete(f"{api}/internal/records", params={"owner": o}, headers=internal_headers(), timeout=10)


class Worker:
    """Brings the state of dns-api to both name servers, and tells which version of each zone they really answer with."""

    def __init__(self):
        self.answers: dict[tuple[str, str], int] = {}    # (role, zone) -> the version it answered with
        self.waiting: dict[tuple[str, str], float] = {}  # since when it does not answer with the version that it should
        self.checked = 0.0
        self.said: dict[str, str] = {}

    def _ask(self, role: str, wanted: dict[str, int], rounds: int) -> list[str]:
        """The zones that the name server does not answer with as wanted. It loads after `rndc reload` came back, hence the rounds."""
        missing = [n for n, serial in wanted.items() if self.answers.get((role, n)) != serial]
        for i in range(rounds):
            if i:
                time.sleep(0.3)
            for n in missing:
                serial = ask_serial(role, n)
                if serial is None:
                    break   # it does not answer at all: the others would only take time
                self.answers[role, n] = serial
            missing = [n for n in missing if self.answers.get((role, n)) != wanted[n]]
            if not missing:
                break
        return missing

    def _role(self, role: str, state: dict) -> dict[str, str]:
        """zone -> what is wrong with it on this name server."""
        changed, refused, bad_conf = sync(role, state)
        # of a zone that another worker makes, the version that there is: the next one takes a moment
        zones = {z["name"]: z.get("file") or z["serial"] for z in state["zones"] if role in roles_of(z) and not (z.get("type") == "secondary" and not z.get("file"))}
        wanted = {n: s for n, s in zones.items() if n not in refused}
        if not changed and wanted and ask_serial(role, next(iter(wanted))) is None:   # one question a round tells whether it still runs
            for key in [k for k in self.answers if k[0] == role]:
                del self.answers[key]
        loaded = reload(role) if changed else True
        missing = self._ask(role, wanted, 5 if changed and loaded else 1)
        if missing and not changed:   # the last time did not work, or it lost them
            loaded = reload(role)
            missing = self._ask(role, wanted, 5 if loaded else 1)
        for n in refused:
            if (role, n) not in self.answers:
                self.answers[role, n] = ask_serial(role, n) or 0
        now, wrong = time.monotonic(), dict(refused)
        for n in zones:
            if n not in missing:
                self.waiting.pop((role, n), None)
                continue
            late = now - self.waiting.setdefault((role, n), now) > 30
            if bad_conf or not loaded or late:
                wrong[n] = bad_conf or ("the name server does not answer with this version yet" if loaded else "the name server could not be loaded again")
        return wrong

    def tick(self) -> None:
        api = catalog.url("dns").rstrip("/")
        r = requests.get(f"{api}/internal/state", headers=internal_headers(), timeout=10)
        r.raise_for_status()
        state = r.json()
        if time.monotonic() - self.checked > 60:   # now and then ask for all again
            self.checked = time.monotonic()
            self.answers.clear()
        wrong: dict[str, str] = {}
        for role in ("auth", "resolver"):
            for n, reason in self._role(role, state).items():
                wrong.setdefault(n, reason)
        for n, reason in wrong.items():
            if self.said.get(n) != reason:
                log.error("zone %s: %s", n, reason)
        self.said = wrong
        zones = {z["id"]: {"serial": min((self.answers.get((role, z["name"]), 0) for role in roles_of(z)), default=0), "error": wrong.get(z["name"])}
                 for z in state["zones"]}
        requests.post(f"{api}/internal/served", json={"host": HOST, "zones": zones}, headers=internal_headers(), timeout=20).raise_for_status()


def ask(name: str, rtype: str) -> list[str] | None:
    """The records of a name as the internet has them, or None when nobody could say."""
    for server in csv("DNS_UPSTREAM"):
        r = run(["dig", "+noall", "+comments", "+answer", "+time=3", "+tries=1", f"@{server}", f"{name}.", rtype], check=False, timeout=10)
        if r.returncode == NOT_FOUND:
            raise RuntimeError("dig is not installed (package bind9-dnsutils)")
        lines = (r.stdout or "").splitlines()
        if r.returncode == 0 and any("status: NOERROR" in x or "status: NXDOMAIN" in x for x in lines):
            rows = [x.split(None, 4) for x in lines if x and not x.startswith(";")]
            return [x[4] for x in rows if len(x) == 5 and x[3] == rtype]
    return None


def find_proof(zone: dict) -> str:
    """Whether the domain is the zone's owner's: it points to our name server, or they wrote the text that we gave them in it."""
    servers_ = ask(zone["name"], "NS")
    if servers_ and set(zone.get("name_servers") or [zone["name_server"]]) & {x.lower().rstrip(".") for x in servers_}:
        return "delegated"
    texts = ask(zone["txt_name"], "TXT")
    if texts and f'"{zone["txt_value"]}"' in texts:
        return "txt"
    return "unknown" if servers_ is None or texts is None else "none"


def check_proofs() -> None:
    api = catalog.url("dns").rstrip("/")
    r = requests.get(f"{api}/internal/proofs", params={"host": HOST}, headers=internal_headers(), timeout=10)
    r.raise_for_status()
    for z in r.json()["zones"]:
        requests.post(f"{api}/internal/zones/{z['id']}/proof", json={"found": find_proof(z)}, headers=internal_headers(), timeout=10)


def watch_proofs() -> None:
    while True:
        try:
            check_proofs()
        except Exception as exc:  # best-effort: an API of before does not have it, or it is down
            log.warning("could not look for the proofs of zones: %s", exc)
        time.sleep(PROOF_INTERVAL)


class Files:
    """Makes the zones that dns-api asks this worker for. Copies wait for other servers, so they do not stand in line with the rest."""

    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="copy")
        self.busy: set[str] = set()

    def _one(self, api: str, job: dict, name_servers: list[str]) -> None:
        try:
            r = requests.put(f"{api}/internal/files/{job['id']}", json=make(job, name_servers), headers=internal_headers(), timeout=60)
            if r.status_code not in (404, 409):   # gone or changed meanwhile: it comes again if it is still wanted
                r.raise_for_status()
        except Exception as exc:
            log.warning("zone %s was not made: %s", job["name"], exc)
        finally:
            self.busy.discard(job["id"])

    def round(self) -> None:
        api = catalog.url("dns").rstrip("/")
        r = requests.get(f"{api}/internal/files/due", params={"host": HOST}, headers=internal_headers(), timeout=20)
        r.raise_for_status()
        body = r.json()
        name_servers = [f"{n}." for n in body.get("name_servers", [])]
        for job in body["zones"]:
            if job["id"] in self.busy:
                continue
            self.busy.add(job["id"])
            if job["type"] == "secondary":
                self.pool.submit(self._one, api, job, name_servers)
            else:
                self._one(api, job, name_servers)


def watch_files() -> None:
    files = Files()
    while True:
        try:
            files.round()
        except Exception as exc:  # best-effort: an API of before does not have it, or it is down
            log.warning("could not ask for zones to make: %s", exc)
            time.sleep(10)
        time.sleep(FILES_INTERVAL)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s  %(message)s")
    threading.Thread(target=watch_files, daemon=True).start()
    threading.Thread(target=watch_proofs, daemon=True).start()   # the internet can be slow, and zones should not wait for it
    worker, last = Worker(), 0.0
    while True:
        if time.monotonic() - last > SWEEP_INTERVAL:
            last = time.monotonic()
            try:
                run_sweep()
            except Exception as exc:  # best-effort: a failing sweep must not stop zone rendering
                log.warning("dns sweep failed: %s", exc)
        try:
            worker.tick()
        except Exception as exc:  # best-effort: API or BIND down; retry on the next tick
            log.warning("dns tick failed: %s", exc)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()