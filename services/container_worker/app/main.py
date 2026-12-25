"""container-worker: runs the containers of this node with Docker (network none) and plumbs each one to its OVN port.

Per container: docker container ct-<id>; netns ct<id8> attached to its PID holding an OVS internal port on br-int whose
iface-id is the container's OVN port. Polls container-api (/internal/ct-agent/<host>) and reconciles idempotently.
Every action runs in a thread, and so does every image pull: the loop goes on for the other containers, and container-api
keeps hearing from the node. What failed is tried again when the user starts it. A worker restart re-plumbs the ports.
"""
from __future__ import annotations

from shared.config import load_service_config

load_service_config("container-worker")

import logging
import os
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import requests
from shared import catalog
from shared.internal import internal_headers
from shared.proc import run

from .plan import plan

log = logging.getLogger("container-worker")
HOST = os.getenv("CONTAINER_HOST") or os.getenv("NODE_NAME", "")
STATE = Path(os.getenv("CONTAINER_STATE_DIR", "/var/lib/cloudx/ct-state"))
INTERVAL = int(os.getenv("CONTAINER_WORKER_INTERVAL", "5"))
LOG_CAP = 16 * 1024
CAPS = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID", "NET_BIND_SERVICE")  # minimum for common images (nginx)

_pids: dict[str, str] = {}    # container id -> docker PID the netns was attached to
_failed: dict[str, tuple] = {}  # container id -> (want, error) of a failed action
_busy: dict[str, Future] = {}   # container id -> the action that runs
_pulls: dict[str, Future] = {}  # image -> its pull
_exits: dict[str, tuple] = {}   # container id -> (times that it ended early, when it was started, when it starts again)
_gone: set[str] = set()         # deleted, until the API has heard it
_restarted: set[str] = set()    # the same for a restart
_heard: set[str] = set()        # the API knows how the last action ended
_hands, _pullers = ThreadPoolExecutor(8, "container"), ThreadPoolExecutor(3, "pull")
RAN_WELL = 600                  # seconds after which a container that ends is started again at once
clock = time.monotonic

def sh(*cmd: str, ok: bool = False, timeout: int = 120) -> str:
    p = run(list(cmd), check=False, timeout=timeout)
    if p.returncode and not ok:
        raise RuntimeError(f"{' '.join(cmd[:3])} failed: {(p.stderr or p.stdout).strip()[:300]}")
    return p.stdout

def logs_of(cid: str) -> str:
    p = run(["docker", "logs", "--tail", "200", names(cid)[0]], check=False, timeout=30)  # docker replays the container's stderr on ours
    return (p.stdout or "") + (p.stderr or "")

def names(cid: str) -> tuple[str, str]:
    return f"ct-{cid}", f"ct{cid[:8]}"

def docker_state() -> dict[str, str]:
    out = sh("docker", "ps", "-a", "--filter", "name=^ct-", "--format", "{{.Names}} {{.State}}")
    return {n[3:]: s for n, s in (ln.split() for ln in out.splitlines() if len(ln.split()) == 2)}

def create(c: dict) -> None:
    name, _ = names(c["id"])
    d = STATE / c["id"]
    d.mkdir(parents=True, exist_ok=True)
    (d / "resolv.conf").write_text("".join(f"nameserver {s}\n" for s in c["dns"]))
    args = ["docker", "create", "--name", name, "--network", "none", "--cpus", str(c["cpu"]), "--memory", f"{c['memory_mb']}m",
            "--pids-limit", "256", "--pull", "never", "--log-driver", "json-file", "--log-opt", "max-size=10m", "--log-opt", "max-file=2", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "-v", f"{d / 'resolv.conf'}:/etc/resolv.conf:ro"]
    if c.get("data_path"):
        args += ["-v", f"{name}-data:{c['data_path']}"]
    for k in CAPS:
        args += ["--cap-add", k]
    for k, v in c["env"].items():
        args += ["-e", f"{k}={v}"]
    sh(*args, "--", c["image"], *c["command"])

def plumb(c: dict) -> None:
    name, dev = names(c["id"])
    pid = sh("docker", "inspect", "-f", "{{.State.Pid}}", name).strip()
    if pid in ("", "0") or _pids.get(c["id"]) == pid:
        return
    sh("ovs-vsctl", "--if-exists", "del-port", "br-int", dev, ok=True)
    sh("ip", "netns", "del", dev, ok=True)
    sh("ip", "netns", "attach", dev, pid)
    sh("ovs-vsctl", "--may-exist", "add-port", "br-int", dev, "--", "set", "Interface", dev, "type=internal",
       f"external_ids:iface-id={c['port_name']}", f"external_ids:cloudx_ct={c['id']}")
    sh("ip", "link", "set", dev, "netns", dev)
    x = ["ip", "netns", "exec", dev, "ip"]
    sh(*x, "link", "set", dev, "address", c["mac"])
    sh(*x, "addr", "replace", f"{c['ip']}/{c['prefix']}", "dev", dev)
    sh(*x, "link", "set", dev, "up")
    sh(*x, "link", "set", "lo", "up")
    if c.get("gateway"):
        sh(*x, "route", "replace", "default", "via", c["gateway"])
    _pids[c["id"]] = pid

def remove(cid: str) -> None:
    name, dev = names(cid)
    sh("docker", "rm", "-f", "-v", name, ok=True)
    sh("docker", "volume", "rm", "-f", f"{name}-data", ok=True)
    sh("ovs-vsctl", "--if-exists", "del-port", "br-int", dev, ok=True)
    sh("ip", "netns", "del", dev, ok=True)
    d = STATE / cid
    for f in d.glob("*"):
        f.unlink(missing_ok=True)
    if d.exists():
        d.rmdir()
    _pids.pop(cid, None)

def _start(c: dict, verb: str = "start") -> None:
    sh("docker", verb, *(("-t", "10") if verb == "restart" else ()), names(c["id"])[0], timeout=60)
    n = _exits[c["id"]][0] if c["id"] in _exits else 0
    _exits[c["id"]] = (n, clock(), None)
    try:
        plumb(c)   # at once, so that it is not without a network for long; the loop tries again
    except RuntimeError as exc:
        log.warning("container %s plumb: %s", c["id"], exc)

def _do(kind: str, c: dict) -> None:
    """One action on one container, in a thread of its own."""
    cid = c["id"]
    try:
        if kind == "delete":
            remove(cid)
            _gone.add(cid)
        elif kind == "create":
            create(c)
            _start(c)
        elif kind == "start":
            _start(c)
        elif kind == "restart":
            _start(c, "restart")
        elif kind == "stop":
            sh("docker", "stop", "-t", "10", names(cid)[0], timeout=60)
            _exits.pop(cid, None)
    except Exception as exc:  # best-effort: one broken container must not stop the others
        log.error("container %s %s: %s", cid, kind, exc)
        _failed[cid] = (c["want"], str(exc)[:300])
    if kind == "restart":
        _restarted.add(cid)

def _pull(image: str) -> None:
    sh("docker", "pull", "-q", image, timeout=900)

def _have_image(image: str) -> bool:
    try:
        sh("docker", "image", "inspect", "-f", "{{.Id}}", image)
        return True
    except RuntimeError:
        return False

def _asked(c: dict) -> bool:
    """The user started it after we said how the last action ended: that sets the status back to creating."""
    return c.get("status") == "creating" and c["id"] in _heard

def _due(c: dict) -> bool:
    """Whether a container that has ended is started now: at once when the user asks or when it ran for a while, else later and later."""
    n, started, due = _exits.get(c["id"], (0, None, None))
    if due is None:
        n = 0 if started is None or clock() - started >= RAN_WELL else n + 1
        due = clock() + (min(10 * 2 ** (n - 1), 300) if n else 0)
        _exits[c["id"]] = (n, started, due)
    return _asked(c) or clock() >= due

def _ended(c: dict) -> dict:
    """The report of a container that ended by itself."""
    code = sh("docker", "inspect", "-f", "{{.State.ExitCode}}", names(c["id"])[0], ok=True).strip()
    due = _exits.get(c["id"], (0, None, None))[2]
    wait = max(0, int(due - clock())) if due is not None else 0
    return {"state": "stopped" if code == "0" else "error", "error": f"it ended with code {code}" + (f" and starts again in {wait} s" if wait else "")}

def _forget(want: dict) -> None:
    for cid in {*_failed, *_exits, *_gone, *_restarted, *_heard, *_pids} - set(want):
        for kept in (_failed, _exits, _pids):
            kept.pop(cid, None)
        for kept in (_gone, _restarted, _heard):
            kept.discard(cid)
    for cid, (wanted, _) in list(_failed.items()):
        if wanted != want[cid]["want"] or _asked(want[cid]):
            _failed.pop(cid)

def tick() -> None:
    api = catalog.url("container").rstrip("/")
    r = requests.get(f"{api}/internal/ct-agent/{HOST}", headers=internal_headers(), timeout=10)
    r.raise_for_status()
    want = {c["id"]: c for c in r.json()["containers"]}
    for cid in [cid for cid, f in _busy.items() if f.done()]:
        _busy.pop(cid)
    _forget(want)
    pulled = {image: _pulls.pop(image).exception() for image in [i for i, f in _pulls.items() if f.done()]}
    for kind, cid in plan(want, docker_state()):
        c = want[cid]
        if cid in _busy or cid in _gone or (cid in _failed and kind != "delete") or (kind == "restart" and cid in _restarted):
            continue
        if kind == "create":
            if exc := pulled.get(c["image"]):
                log.error("container %s: %s", cid, exc)
                _failed[cid] = (c["want"], str(exc)[:300])
                continue
            if c["image"] in _pulls:
                continue
            if not _have_image(c["image"]):
                _pulls[c["image"]] = _pullers.submit(_pull, c["image"])
                continue
        if kind == "start" and not _due(c):
            continue
        _heard.discard(cid)
        _busy[cid] = _hands.submit(_do, kind, c)
    acting = {cid for cid, f in _busy.items() if not f.done()}   # asked first: what ends after this was not seen as it is now
    have = docker_state()
    report: dict = {}
    for cid, c in want.items():
        if cid in _gone:
            report[cid] = {"state": "deleted"}
        elif cid in acting or c["want"] == "deleting":
            continue
        elif cid in _failed:
            report[cid] = {"state": "error", "error": _failed[cid][1]}
        elif have.get(cid) == "running":
            try:
                plumb(c)
                report[cid] = {"state": "running", "logs": logs_of(cid)[-LOG_CAP:]}
            except RuntimeError as exc:
                log.error("container %s plumb: %s", cid, exc)
                report[cid] = {"state": "error", "error": str(exc)[:300]}
        elif cid in have:
            _pids.pop(cid, None)
            report[cid] = {**({"state": "stopped"} if c["want"] == "stopped" else _ended(c)), "logs": logs_of(cid)[-LOG_CAP:]}
        if cid in report:
            report[cid]["restarted"] = cid in _restarted
    if report:
        requests.post(f"{api}/internal/ct-agent/{HOST}/report", json={"containers": report}, headers=internal_headers(),
                      timeout=10).raise_for_status()
        _heard.update(report)
        for cid in report:
            if report[cid]["restarted"]:
                _restarted.discard(cid)

def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s  %(message)s")
    if not HOST:
        raise SystemExit("container-worker: container_host is not set")
    STATE.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            tick()
        except Exception as exc:  # best-effort: API restarting or briefly unreachable; retry next tick
            log.warning("tick failed: %s", exc)
        time.sleep(INTERVAL)

if __name__ == "__main__":
    main()