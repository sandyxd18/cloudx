"""container-worker: runs the containers of this node with Docker (network none) and plumbs each one to its OVN port.

Per container: docker container ct-<id>; netns ct<id8> attached to its PID holding an OVS internal port on br-int whose
iface-id is the container's OVN port. Polls container-api (/internal/ct-agent/<host>) and reconciles idempotently.
Every action runs in a thread, and so does every image pull: the loop goes on for the other containers, and container-api
keeps hearing from the node. What failed is tried again when the user starts it. A worker restart re-plumbs the ports.
"""
from __future__ import annotations

from shared.config import load_service_config

load_service_config("container-worker", beside="compute-worker")   # for console_proxy_host, _cert and _key

import logging
import os
import re
import signal
import time
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import requests
from shared import catalog
from shared.ct_validate import full_image
from shared.internal import internal_headers
from shared.proc import run

from . import execs, images, mounts
from .plan import plan

log = logging.getLogger("container-worker")
HOST = os.getenv("CONTAINER_HOST") or os.getenv("NODE_NAME", "")
STATE = Path(os.getenv("CONTAINER_STATE_DIR", "/var/lib/cloudx/ct-state"))
INTERVAL = int(os.getenv("CONTAINER_WORKER_INTERVAL", "5"))
LOG_CAP = 16 * 1024
KEEP_HOURS = float(os.getenv("CONTAINER_IMAGE_KEEP_HOURS") or 24)   # 0: images stay
MEMINFO = Path("/proc/meminfo")
OURS = re.compile(r"\A[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
CAPS = ("CHOWN", "DAC_OVERRIDE", "FOWNER", "SETUID", "SETGID", "NET_BIND_SERVICE")  # minimum for common images (nginx)

_pids: dict[str, str] = {}    # container id -> docker PID the netns was attached to
_failed: dict[str, tuple] = {}  # container id -> (want, error) of a failed action
_again: dict[str, float] = {}   # container id -> when a failed action is tried again, for what may work later
_busy: dict[str, Future] = {}   # container id -> the action that runs
_pulls: dict[tuple, Future] = {}  # (image, id of the registry login) -> its pull
_exits: dict[str, tuple] = {}   # container id -> (times that it ended early, when it was started, when it starts again)
_limits: dict[str, tuple] = {}  # container id -> (cpu, memory, error) that Docker refused
_gone: set[str] = set()         # deleted, until the API has heard it
_restarted: set[str] = set()    # the same for a restart
_heard: set[str] = set()        # the API knows how the last action ended
_exec_server = None             # when this node runs commands for users
_hands, _pullers = ThreadPoolExecutor(8, "container"), ThreadPoolExecutor(3, "pull")
TRY_AGAIN = 30                  # seconds
RAN_WELL = 600                  # seconds after which a container that ends is started again at once
clock = time.monotonic

def sh(*cmd: str, ok: bool = False, timeout: int = 120, env: dict | None = None) -> str:
    p = run(list(cmd), check=False, timeout=timeout, env=env)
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

def memory_mb() -> int:
    """What this node gives to containers: `container_memory_mb`, or half of its memory, because servers run here too."""
    if given := os.getenv("CONTAINER_MEMORY_MB"):
        return int(given)
    return int(re.search(r"MemTotal:\s+(\d+)", MEMINFO.read_text())[1]) // 2048

def limits_of(ids: list[str]) -> dict[str, tuple]:
    """The (CPUs, MB) that Docker holds the containers to."""
    if not ids:
        return {}
    out = sh("docker", "inspect", "-f", "{{.Name}} {{.HostConfig.NanoCpus}} {{.HostConfig.Memory}}", *(names(i)[0] for i in ids), ok=True)
    return {n[4:]: (int(cpu) / 1e9, int(mem) // 2 ** 20) for n, cpu, mem in (ln.split() for ln in out.splitlines() if len(ln.split()) == 3)}

def ready(c: dict) -> list:
    """Its volumes and shares are mounted; the shares need its network first. Gives what `mounts.limit` needs."""
    if mounts.shares(c):
        mounts.hold_network(STATE, c)
        try:
            plumb(c)
        except RuntimeError as exc:
            raise mounts.NotYet(str(exc)) from None
    return mounts.ensure(STATE, c, HOST)

def create(c: dict) -> None:
    name, _ = names(c["id"])
    d = STATE / c["id"]
    d.mkdir(parents=True, exist_ok=True)
    (d / "resolv.conf").write_text("".join(f"nameserver {s}\n" for s in c["dns"]))
    ready(c)   # Docker wants the directories to be there
    network = f"container:{mounts.holder(c['id'])}" if mounts.shares(c) else "none"
    args = ["docker", "create", "--name", name, "--network", network, "--cpus", str(c["cpu"]), "--memory", f"{c['memory_mb']}m", "--memory-swap", f"{c['memory_mb'] * 2}m",
            "--pids-limit", "256", "--pull", "never", "--log-driver", "json-file", "--log-opt", "max-size=10m", "--log-opt", "max-file=2", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "-v", f"{d / 'resolv.conf'}:/etc/resolv.conf:ro"]
    if c.get("data_path"):
        args += ["-v", f"{name}-data:{c['data_path']}"]
    args += mounts.docker_args(STATE, c)
    for k in CAPS:
        args += ["--cap-add", k]
    for k, v in c["env"].items():
        args += ["-e", f"{k}={v}"]
    sh(*args, "--", full_image(c["image"]), *c["command"])

def _pid(name: str) -> str:
    return sh("docker", "inspect", "-f", "{{.State.Pid}}", name).strip()

def plumb(c: dict) -> None:
    name, dev = names(c["id"])
    pid = _pid(mounts.holder(c["id"]) if mounts.shares(c) else name)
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
    mounts.release(STATE, cid)   # while it has its network
    sh("ovs-vsctl", "--if-exists", "del-port", "br-int", dev, ok=True)
    sh("ip", "netns", "del", dev, ok=True)
    d = STATE / cid
    for f in d.glob("*"):
        f.unlink(missing_ok=True)
    if d.exists():
        d.rmdir()
    _pids.pop(cid, None)

def _start(c: dict, verb: str = "start") -> None:
    volumes = ready(c)   # a reboot takes the mounts away
    sh("docker", verb, *(("-t", "10") if verb == "restart" else ()), names(c["id"])[0], timeout=60)
    n = _exits[c["id"]][0] if c["id"] in _exits else 0
    _exits[c["id"]] = (n, clock(), None)
    try:
        plumb(c)   # at once, so that it is not without a network for long; the loop tries again
    except RuntimeError as exc:
        log.warning("container %s plumb: %s", c["id"], exc)
    if volumes:
        mounts.limit(_pid(names(c["id"])[0]), volumes)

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
        elif kind == "limits":
            _limits[cid] = (c["cpu"], c["memory_mb"], None)
            sh("docker", "update", "--cpus", str(c["cpu"]), "--memory", f"{c['memory_mb']}m", "--memory-swap", f"{c['memory_mb'] * 2}m", names(cid)[0])
        elif kind == "unknown":
            log.warning("container %s is not known to container-api: it is stopped, and kept with its data", cid)
            if c["there"]:
                sh("docker", "stop", "-t", "10", names(cid)[0], timeout=60)
            mounts.release(STATE, cid)   # somebody else may get its volumes
            sh("ovs-vsctl", "--if-exists", "del-port", "br-int", names(cid)[1], ok=True)
            sh("ip", "netns", "del", names(cid)[1], ok=True)
    except Exception as exc:  # best-effort: one broken container must not stop the others
        log.error("container %s %s: %s", cid, kind, exc)
        if kind == "limits":   # it runs on with the old ones
            _limits[cid] = (c["cpu"], c["memory_mb"], f"the new limits were refused: {exc}"[:300])
            return
        _failed[cid] = (c["want"], str(exc)[:300])
        if isinstance(exc, mounts.NotYet):
            _again[cid] = clock() + TRY_AGAIN
    if kind == "restart":
        _restarted.add(cid)

def _on_node(image: str) -> bool:
    try:
        sh("docker", "image", "inspect", "-f", "{{.Id}}", image)
        return True
    except RuntimeError:
        return False

def _pull(image: str, registry: dict | None) -> None:
    images.check_address(image)
    there = _on_node(image)
    with images.login(registry) as env:
        if registry:
            images.note(STATE, image, private=True, there=there)   # before it is there
        sh("docker", "pull", "-q", image, timeout=900, env=env)
    if not registry:
        images.note(STATE, image, private=False, there=there)

def clean_images(want: dict) -> None:
    """Remove the images that nobody has used for a while. Docker refuses for one that a container still has."""
    for image in images.unused(STATE, {full_image(c["image"]) for c in want.values()} | {i for i, _ in _pulls}, KEEP_HOURS):
        try:
            sh("docker", "image", "rm", image)
            log.info("image %s removed: no container used it for %g hours", image, KEEP_HOURS)
        except RuntimeError as exc:
            if _on_node(image):
                log.warning("image %s stays: %s", image, exc)
                continue
        images.forget(STATE, image)

def _asked(c: dict) -> bool:
    """The user started it after we said how the last action ended: that sets the status back to creating."""
    return c.get("status") == "creating" and c["id"] in _heard

def _exit_code(cid: str) -> str:
    return sh("docker", "inspect", "-f", "{{.State.ExitCode}}", names(cid)[0], ok=True).strip()

def _stays_down(c: dict) -> bool:
    policy = c.get("restart_policy") or "always"
    return policy == "no" or (policy == "on-failure" and _exit_code(c["id"]) == "0")

def _due(c: dict) -> bool:
    """Whether a container that has ended is started now: at once when the user asks or when it ran for a while, else later and later."""
    n, started, due = _exits.get(c["id"], (0, None, None))
    if c.get("status") == "creating" and started is None:   # nobody has started it yet
        return True
    if _stays_down(c):
        return _asked(c)
    if due is None:
        n = 0 if started is None or clock() - started >= RAN_WELL else n + 1
        due = clock() + (min(10 * 2 ** (n - 1), 300) if n else 0)
        _exits[c["id"]] = (n, started, due)
    return _asked(c) or clock() >= due

def _ended(c: dict) -> dict:
    """The report of a container that ended by itself."""
    code = _exit_code(c["id"])
    number = int(code) if code.lstrip("-").isdigit() else None
    if _stays_down(c):
        return {"state": "stopped" if code == "0" else "error", "error": None if code == "0" else f"it ended with code {code}", "exit_code": number}
    due = _exits.get(c["id"], (0, None, None))[2]
    wait = max(0, int(due - clock())) if due is not None else 0
    return {"state": "stopped" if code == "0" else "error", "error": f"it ended with code {code}" + (f" and starts again in {wait} s" if wait else ""), "exit_code": number}

def _forget(want: dict) -> None:
    for cid in {*_failed, *_again, *_exits, *_gone, *_restarted, *_heard, *_pids, *_limits} - set(want):
        for kept in (_failed, _again, _exits, _pids, _limits):
            kept.pop(cid, None)
        for kept in (_gone, _restarted, _heard):
            kept.discard(cid)
    for cid, (wanted, _) in list(_failed.items()):
        if wanted != want[cid]["want"] or _asked(want[cid]) or clock() >= _again.get(cid, float("inf")):
            _failed.pop(cid)
            _again.pop(cid, None)

def tick() -> dict:
    """One look at what this node has to run, which it gives back."""
    api = catalog.url("container").rstrip("/")
    r = requests.get(f"{api}/internal/ct-agent/{HOST}", headers=internal_headers(), timeout=10,
                     params={"memory_mb": memory_mb(), "can_mount": True, **({"exec_url": execs.address(HOST)} if _exec_server else {})})
    r.raise_for_status()
    want = {c["id"]: c for c in r.json()["containers"]}
    for cid in [cid for cid, f in _busy.items() if f.done()]:
        _busy.pop(cid)
    _forget(want)
    pulled = {pull: _pulls.pop(pull).exception() for pull in [p for p, f in _pulls.items() if f.done()]}
    there = docker_state()
    for kind, cid in plan(want, there):
        c = want[cid]
        if cid in _busy or cid in _gone or (cid in _failed and kind != "delete") or (kind == "restart" and cid in _restarted):
            continue
        if kind == "create":
            image, registry = full_image(c["image"]), c.get("registry")
            pull = (image, registry and registry["id"])
            if exc := pulled.get(pull):
                log.error("container %s: %s", cid, exc)
                _failed[cid] = (c["want"], str(exc)[:300])
                continue
            if pull in _pulls:
                continue
            if pull not in pulled and (registry or not images.open_to_all(STATE, image) or not _on_node(image)):
                _pulls[pull] = _pullers.submit(_pull, image, registry)
                continue
        if kind == "start" and not _due(c):
            continue
        _heard.discard(cid)
        _busy[cid] = _hands.submit(_do, kind, c)
    for cid, held in limits_of([cid for cid in want if cid in there and cid not in _busy and want[cid]["want"] != "deleting"]).items():
        asked = (want[cid]["cpu"], want[cid]["memory_mb"])
        if held != asked and _limits.get(cid, ())[:2] != asked:
            _busy[cid] = _hands.submit(_do, "limits", want[cid])
    for cid in {cid for cid, state in there.items() if state == "running"} | mounts.left(STATE):
        if cid not in want and cid not in _busy and OURS.match(cid):
            _busy[cid] = _hands.submit(_do, "unknown", {"id": cid, "want": None, "there": cid in there})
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
                report[cid] = {"state": "running", "error": _limits.get(cid, (0, 0, None))[2], "logs": logs_of(cid)[-LOG_CAP:]}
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
    return want

def _end(*_) -> None:
    """Without waiting for a pull: the next worker starts it again."""
    execs.stop()
    os._exit(0)

def main() -> None:
    global _exec_server
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s  %(message)s")
    if not HOST:
        raise SystemExit("container-worker: container_host is not set")
    STATE.mkdir(parents=True, exist_ok=True)
    _exec_server = execs.start(HOST)
    signal.signal(signal.SIGTERM, _end)
    cleaned = clock()
    while True:
        try:
            want = tick()
            if clock() - cleaned >= 600:
                cleaned = clock()
                clean_images(want)
        except Exception as exc:  # best-effort: API restarting or briefly unreachable; retry next tick
            log.warning("tick failed: %s", exc)
        time.sleep(INTERVAL)

if __name__ == "__main__":
    main()