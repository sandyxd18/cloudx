"""ha-watchdog: self-fencing for a compute node that ha-api can no longer hear.

If ha-api is unreachable for HA_WATCHDOG_TIMEOUT seconds and the node is isolated (a peer still reaches ha-api, or no
peer answers), the protected VMs of this node are destroyed so ha-api can evacuate them without a duplicate running.
Deliberately not a thread of compute-worker: a hung worker must not take the watchdog down with it.
A domain that has a live-migration job running is left alone for up to HA_WATCHDOG_MIGRATION_GRACE seconds: ha-api does not
evacuate a MIGRATING server, so nothing runs a second copy, and destroying it would kill the guest in the middle of the move.
It also looks after the services of the node (units.py), beside the fencing and never in its way.
ponytail: needs at least two compute nodes (peers); the protected list can be a few seconds stale.
"""
from __future__ import annotations

from shared.config import load_service_config

load_service_config("ha-watchdog", beside="compute-worker")   # the name of the node, and how it reaches the controllers

import json
import logging
import os
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests
from shared import catalog
from shared.internal import internal_headers, token_matches
from shared.proc import run
from shared.watchdog_logic import decide

from . import units

log = logging.getLogger("ha-watchdog")
HOST = os.getenv("HA_WATCHDOG_HOST") or os.getenv("COMPUTE_HOST") or os.getenv("NODE_NAME", "cloudx-compute-01")   # as compute-worker has it
PEERS = [p.strip().rstrip("/") for p in os.getenv("HA_WATCHDOG_PEERS", "").split(",") if p.strip()]
TIMEOUT = float(os.getenv("HA_WATCHDOG_TIMEOUT", "45"))
DRY_RUN = os.getenv("HA_WATCHDOG_DRY_RUN", "false").lower() in ("1", "true", "yes")
PORT = int(os.getenv("HA_WATCHDOG_PORT", "8021"))
BIND = os.getenv("HA_WATCHDOG_BIND", "0.0.0.0")
LIBVIRT_URI = os.getenv("LIBVIRT_URI", "qemu:///system")
STATE_DIR = Path(os.getenv("HA_WATCHDOG_STATE_DIR", "/var/lib/cloudx/ha-watchdog"))
FLAG = STATE_DIR / "fenced"   # compute-worker reads this path: while it exists, no auto-restart
CACHE = STATE_DIR / "protected.json"
PEER_CACHE = STATE_DIR / "peers.json"   # the peers that ha-api named, for when it cannot be asked any more
HA_URL_FILE = STATE_DIR / "ha_api_url"   # last ha-api URL that resolved; used when the catalog cannot be reached
MIGRATION_GRACE = float(os.getenv("HA_WATCHDOG_MIGRATION_GRACE", "1800"))  # the default live_migration_timeout
INTERVAL = 5
ASKED, ASK_AGAIN = 5, 60   # so many of the peers that ha-api names are asked, and so often it is seen whether they answer
FRESH = 20  # a peer counts our contact with ha-api as alive for this long


class State:
    def __init__(self, now: float):
        self.last_ok = now
        self.killed = False
        self.peers_at: float | None = None   # when the peers were last looked at
        self.down: list[str] = []   # services of the node that do not work, for ha-api
        self.busy_since: float | None = None  # when a domain was first left alone because of a migration job
        self.destroyed: set[str] = set()  # destroyed during this isolation, so a later pass does not do it twice


def _saved_ha_url() -> str:
    try:
        return HA_URL_FILE.read_text().strip()
    except OSError:
        return ""


def _remember_ha_url(url: str) -> None:
    if _saved_ha_url() == url:
        return
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = HA_URL_FILE.with_suffix(".tmp")
        tmp.write_text(url + "\n")
        tmp.replace(HA_URL_FILE)
    except OSError as exc:  # best-effort: without it a cold start with a dead catalog simply counts as silent
        log.warning("could not save the ha-api URL: %s", exc)


def ha_api_url() -> str:
    """The ha-api URL list. When the catalog cannot name it, the last one that resolved (kept across restarts) stands in,
    so a dead auth is not mistaken for a silent ha-api; with nothing saved the CatalogError propagates."""
    try:
        url = catalog.url("ha")
    except catalog.CatalogError as exc:
        saved = _saved_ha_url()
        if not saved:
            raise
        log.warning("ha-api URL unresolved (%s), using the last one that resolved: %s", exc, saved)
        return saved
    _remember_ha_url(url.strip())
    return url


def fetch(method: str, path: str, body: dict | None = None):
    """(reachable, response). Any HTTP answer, even a 5xx or a refused connection, means the network path works."""
    reachable, fallback = False, None
    try:
        bases = [u.strip().rstrip("/") for u in ha_api_url().split(",") if u.strip()]  # several ha-api instances
    except catalog.CatalogError as exc:
        log.warning("ha-api URL unresolved and none saved, counted as silent: %s", exc)  # same as every instance timing out
        return False, None
    for base in bases:  # first instance that answers properly wins; a 5xx only counts as reachable
        try:
            r = requests.request(method, base + path, json=body, headers=internal_headers(), timeout=5)
        except requests.ConnectionError as exc:
            reachable = reachable or "refused" in str(exc).lower() or "111" in str(exc)
            continue
        except requests.RequestException:
            continue
        if r.status_code < 500:
            return True, r
        reachable, fallback = True, fallback or r
    return reachable, fallback


def known_peers() -> list[str]:
    """The other watchdogs: those in the configuration, else those of ha-api that answered when they were last looked at."""
    if PEERS:
        return PEERS
    try:
        return json.loads(PEER_CACHE.read_text())
    except (OSError, ValueError):
        return []


def _ask(url: str) -> bool | None:
    """Whether this peer reaches ha-api; None when it does not answer."""
    try:
        r = requests.get(url + "/reach", headers=internal_headers(), timeout=3)
        return bool(r.json().get("ha_api")) if r.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None


def _ask_all(urls: list[str]) -> dict[str, bool]:
    if not urls:
        return {}
    with ThreadPoolExecutor(max_workers=16) as pool:   # side by side: a rack that is off must not hold this one up
        return {url: answer for url, answer in zip(urls, pool.map(_ask, urls)) if answer is not None}


def ask_peers() -> list[bool]:
    return list(_ask_all(known_peers()).values())


def meet_peers(named: list[str]) -> None:
    """Remember which peers answer now. One that never did (its port is closed) says nothing by its silence later:
    without this every node would take itself for the one that is cut off when all controllers are down."""
    PEER_CACHE.write_text(json.dumps(list(_ask_all(random.sample(named, min(len(named), ASKED))))))


def load_cache() -> list[str]:
    try:
        return json.loads(CACHE.read_text()).get("domains", [])
    except (OSError, ValueError):
        return []


def migrating(domain: str) -> bool:
    """True when libvirt runs a migration job on the domain. A job of another kind (a snapshot, a save) does not count,
    because ha-api evacuates such a server; a libvirt that names no operation is taken to mean a migration."""
    r = run(["virsh", "-c", LIBVIRT_URI, "domjobinfo", domain], check=False)
    if r.returncode != 0:
        return False  # not running: nothing to protect
    kind = operation = ""
    for line in (r.stdout or "").splitlines():
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip().lower()
        if key == "job type":
            kind = value
        elif key == "operation":
            operation = value
    if kind in ("", "none"):
        return False
    return not operation or "migration" in operation


def kill(domains: list[str]) -> None:
    if DRY_RUN:
        log.warning("dry-run: would destroy %s", domains)
        return
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    FLAG.write_text(json.dumps(domains))  # before destroy, so compute-worker cannot restart what we kill
    for d in domains:
        r = run(["virsh", "-c", LIBVIRT_URI, "destroy", d], check=False)
        log.warning("fenced %s (rc=%s)", d, r.returncode)


def step(st: State, now: float) -> None:
    ok, r = fetch("GET", f"/internal/protected-domains/{HOST}")
    if ok:
        st.last_ok, st.killed, st.busy_since = now, False, None
        st.destroyed.clear()
        if r is not None and r.status_code == 200:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            CACHE.write_text(json.dumps(r.json()))
            _, answer = fetch("POST", f"/internal/watchdog/{HOST}", {"port": PORT, "down": st.down})
            if (answer is not None and answer.status_code == 200 and "peers" in answer.json() and not PEERS
                    and (st.peers_at is None or now - st.peers_at >= ASK_AGAIN)):
                st.peers_at = now
                meet_peers(answer.json()["peers"])
            if FLAG.exists():
                _, h = fetch("GET", f"/internal/hosts/{HOST}")
                if h is not None and h.status_code == 200 and h.json().get("state") == "up":
                    FLAG.unlink(missing_ok=True)
        return
    if st.killed or now - st.last_ok < TIMEOUT:
        return
    domains = [d for d in load_cache() if d not in st.destroyed]
    verdict = decide(now, st.last_ok, TIMEOUT, ask_peers(), bool(known_peers()), domains)
    log.warning("ha-api silent for %.0fs: %s", now - st.last_ok, verdict)
    if verdict == "kill":
        busy = [d for d in domains if migrating(d)]
        if busy and st.busy_since is None:
            st.busy_since = now
        if busy and now - st.busy_since < MIGRATION_GRACE:
            log.warning("not destroying %s yet: a live migration is running", busy)
            domains = [d for d in domains if d not in busy]
        else:
            busy = []
        if domains:
            kill(domains)
            st.destroyed.update(domains)
        st.killed = not busy  # while a domain waits for its migration, look again on the next pass


def serve_reach(st: State) -> None:
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            token = os.getenv("INTERNAL_TOKEN", "")
            if self.path != "/reach" or not token_matches(self.headers.get("X-Internal-Token", ""), token):
                self.send_response(401)
                self.end_headers()
                return
            body = json.dumps({"ha_api": time.monotonic() - st.last_ok < FRESH}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    ThreadingHTTPServer((BIND, PORT), H).serve_forever()


def check(st: State, checks: units.Checks) -> None:
    try:
        st.down = checks.look(time.monotonic())
    except Exception:  # best-effort: looked at again in a moment
        log.exception("the services of the node were not checked")


def check_loop(st: State) -> None:
    checks = units.Checks()
    while True:
        check(st, checks)
        time.sleep(units.INTERVAL)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    if not HOST:
        raise SystemExit("ha-watchdog: set ha_watchdog_host (the node name ha-api knows)")
    st = State(time.monotonic())
    threading.Thread(target=serve_reach, args=(st,), daemon=True).start()
    if units.UNITS:
        threading.Thread(target=check_loop, args=(st,), daemon=True).start()
    while True:
        try:
            step(st, time.monotonic())
        except Exception:  # best-effort: one bad pass must not stop the watchdog
            log.exception("watchdog step failed")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
