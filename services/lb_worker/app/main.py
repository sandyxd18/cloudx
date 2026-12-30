"""lb-worker: runs the haproxy of every ALB placed on this compute node.

For each load balancer it owns, the worker keeps:
  netns qlb-<id>   holding an OVS internal port on br-int whose iface-id is the VIP port, so ovn-controller binds the
                   VIP port to this node and the VIP answers from inside the namespace;
  haproxy          started inside that namespace from the config rendered by shared.haproxy_cfg;
  keepalived       when the load balancer has a side on another node too. The namespace then has a port of its own, both sides
                   listen on the VIP, and the keepalived of the two decide who has it. That goes on while load-balancer-api is away.
It polls load-balancer-api (/internal/lb-agent/<host>) and reconciles. It reports which revision of each load balancer it runs, or why
haproxy refused it (the one before keeps running), what it stopped, and haproxy's own health-check results.
ponytail: poll every 5s; subscribe to cloudx.events if config changes must apply sooner.
"""
from __future__ import annotations

from shared.config import load_service_config

load_service_config("lb-worker")

import csv
import hashlib
import io
import logging
import os
import shutil
import socket
import sys
import threading
import time
from pathlib import Path

import requests
from shared import catalog
from shared.haproxy_cfg import keep_state, render
from shared.internal import internal_headers
from shared.proc import run
from shared.samples import Rates, Samples

log = logging.getLogger("lb-worker")
HOST = os.getenv("NODE_NAME") or os.getenv("COMPUTE_HOST", "")
ROOT = Path(os.getenv("LB_STATE_DIR", "/var/lib/cloudx/lb"))
PROC = Path("/proc")
INTERVAL = int(os.getenv("LB_WORKER_INTERVAL", "5"))
WARN_REPEAT_SECONDS = 300   # a tick that keeps failing is logged again this often

_applied: dict[str, str] = {}   # lb id -> sha of the config, certificates and CRLs haproxy is running
_reported: dict[str, str] = {}  # member id -> last status sent
_yielded: dict[str, str] = {}   # lb id -> the last request to give the address away that was done
_raw: dict[str, dict[str, dict[str, int]]] = {}   # lb id -> listener or member -> haproxy's counters the last time
_unsent: dict[str, dict[str, dict[str, int]]] = {}   # lb id -> the same -> counted since load-balancer-api took it
_chassis = ""
_told: dict | None = None       # the last report about load balancers that load-balancer-api took
SAMPLE_INTERVAL = int(os.getenv("SAMPLE_INTERVAL", "30"))   # seconds between two samples for telemetry-api
_measured = float("-inf")
rates, samples = Rates(), Samples()


def sh(*cmd: str, ok: bool = False) -> str:
    p = run(list(cmd), check=False, timeout=30)
    if p.returncode and not ok:
        raise RuntimeError(f"{' '.join(cmd[:4])} failed: {(p.stderr or p.stdout).strip()[:200]}")
    return p.stdout


def names(lb_id: str) -> tuple[str, str]:
    return f"qlb-{lb_id[:8]}", f"lb{lb_id[:8]}"


def addresses(ns: str, dev: str) -> list[str]:
    """`address/prefix` of the device, the ones that we or keepalived gave it."""
    out = sh("ip", "netns", "exec", ns, "ip", "-o", "addr", "show", "dev", dev, "scope", "global", ok=True)
    return [line.split()[3] for line in out.splitlines() if len(line.split()) > 3]


# five times, because it takes OVN a moment to send the packets of a port that is new here
ANNOUNCE = r"""
import socket, sys, time
mac, ip = bytes.fromhex(sys.argv[2].replace(":", "")), socket.inet_aton(sys.argv[3])
s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)
s.bind((sys.argv[1], 0x0806))
for _ in range(5):
    s.send(b"\xff" * 6 + mac + bytes.fromhex("08060001080006040001") + mac + ip + b"\0" * 6 + ip)
    time.sleep(1)
"""


def announce(ns: str, dev: str, mac: str, address: str) -> None:
    """Tell the neighbours whose address it is now (gratuitous ARP), while the work goes on."""
    threading.Thread(target=sh, args=("ip", "netns", "exec", ns, sys.executable, "-c", ANNOUNCE, dev, mac, address), kwargs={"ok": True}, daemon=True).start()


def ensure_netns(lb: dict) -> None:
    (ns, dev), side = names(lb["id"]), lb.get("side")
    port, mac, address = (side["port_name"], side["mac"], side["address"]) if side else (lb["vip_port_name"], lb["vip_mac"], lb["vip_address"])
    if ns not in sh("ip", "netns", "list", ok=True):
        sh("ip", "netns", "add", ns)
    sh("ovs-vsctl", "--may-exist", "add-port", "br-int", dev, "--", "set", "Interface", dev, "type=internal",
       f"external_ids:iface-id={port}", f"external_ids:cloudx_lb={lb['id']}")
    if run(["ip", "link", "show", dev], check=False).returncode == 0:  # still in the root namespace
        sh("ip", "link", "set", dev, "netns", ns)
    x = ["ip", "netns", "exec", ns, "ip"]
    if side:   # haproxy listens on the VIP on both sides, and only one of them has it
        sh("ip", "netns", "exec", ns, "sysctl", "-q", "-w", "net.ipv4.ip_nonlocal_bind=1")
    keep = {f"{address}/{lb['vip_prefix']}"} | ({f"{lb['vip_address']}/{lb['vip_prefix']}"} if side and pid_of(ROOT / lb["id"], "keepalived") else set())
    there = addresses(ns, dev)
    for old in there:   # of the time that it had one side, or two
        if old not in keep:
            sh(*x, "addr", "del", old, "dev", dev, ok=True)
    sh(*x, "link", "set", dev, "address", mac)
    sh(*x, "addr", "replace", f"{address}/{lb['vip_prefix']}", "dev", dev)
    sh(*x, "link", "set", dev, "up")
    sh(*x, "link", "set", "lo", "up")
    if lb.get("vip_gateway"):
        sh(*x, "route", "replace", "default", "via", lb["vip_gateway"])
    if not side and f"{address}/{lb['vip_prefix']}" not in there:
        announce(ns, dev, mac, address)   # it can have been on another node, or with the MAC address of a side


def pid_of(d: Path, what: str = "haproxy") -> int | None:
    """The haproxy or keepalived of this directory. After a reboot the number may be that of any other process, which must not get its signals."""
    try:
        pid = int((d / f"{what}.pid").read_text().split()[0])
        return pid if str(d / f"{what}.cfg").encode() in (PROC / str(pid) / "cmdline").read_bytes().split(b"\0") else None
    except (OSError, ValueError, IndexError):
        return None


def _write(path: str, text: str) -> None:
    """Whole or not at all, and for root only: some of them have a private key."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    new = p.with_name(p.name + ".new")
    new.unlink(missing_ok=True)
    with os.fdopen(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
        fh.write(text)
    new.replace(p)


def fetch_certificate(cert: dict) -> None:
    """A file that this node does not have yet. Its name has the digest, so one that is there is the right one."""
    def right(text: str) -> bool:
        return hashlib.sha256(text.encode()).hexdigest() == cert["digest"]
    p = Path(cert["path"])
    if p.exists() and right(p.read_text()):
        return
    r = requests.get(f"{catalog.url('load-balancer').rstrip('/')}/internal/lb-agent/{HOST}/certificates/{cert['id']}", headers=internal_headers(), timeout=30)
    if r.status_code >= 400:
        try:
            why = r.json().get("detail")
        except ValueError:
            why = None
        raise RuntimeError(f"certificate {cert['id']}: {why or f'load-balancer-api answered {r.status_code}'}")
    if not right(text := r.json()["pem"]):
        raise RuntimeError(f"certificate {cert['id']} was changed a moment ago")
    _write(cert["path"], text)


def pem_files(listeners: list[dict]) -> dict[str, str | None]:
    """path -> content of the files that go with the configuration; None: a certificate, which fetch_certificate gets."""
    out: dict[str, str | None] = {}
    for ls in listeners:
        out.update({c["path"]: None for c in ls.get("certificates") or []})
        out.update({ls[path]: ls[text] for path, text in (("ssl_cert_path", "ssl_pem"), ("client_ca_path", "client_ca_pem"), ("client_crl_path", "client_crl_pem")) if ls.get(text)})
        out.update({p["member_ca_path"]: p["member_ca_pem"] for p in ls["pools"] if p.get("member_ca_pem")})
    return out


def with_crt_lists(d: Path, listeners: list[dict]) -> tuple[list[dict], dict[str, str]]:
    """haproxy takes 64 words on a line, so several certificates of a listener go in a file. (the listeners with it, path -> content)"""
    out, files = [], {}
    for ls in listeners:
        paths = [c["path"] for c in ls.get("certificates") or []]
        if len(paths) > 1:
            text = "".join(f"{p}\n" for p in paths)
            path = str(d / f"{ls['id']}-{hashlib.sha256(text.encode()).hexdigest()[:12]}.list")
            ls, files[path] = {**ls, "crt_list_path": path}, text
        out.append(ls)
    return out, files


def apply_lb(lb: dict, listeners: list[dict]) -> None:
    d = ROOT / lb["id"]
    d.mkdir(parents=True, exist_ok=True)
    listeners, lists = with_crt_lists(d, listeners)
    files = {**pem_files(listeners), **lists}
    cfg = render(lb, listeners, stats_socket=str(d / "stats.sock"), state_file=str(d / "servers.state"))
    # haproxy reads the PEM files only when it starts, and the path of a CRL stays the same: a new one has to change the digest too
    # and with another port of the namespace the configuration can be the same
    digest = hashlib.sha256("\0".join([cfg, (lb.get("side") or {}).get("port_name", ""), *(text or path for path, text in files.items())]).encode()).hexdigest()
    pid = pid_of(d)
    if _applied.get(lb["id"]) == digest and pid:
        return
    for ls in listeners:
        for cert in ls.get("certificates") or []:
            fetch_certificate(cert)
    if not lb.get("side"):
        stop_keepalived(d)   # before the VIP is an address like any other again
    if pid:
        count(lb["id"])   # the next one starts at zero
    for path, text in files.items():
        if text is not None:
            _write(path, text)
    ensure_netns(lb)
    try:
        (d / "servers.state").write_text(keep_state(ask(lb["id"], "show servers state") if pid else "", listeners))
    except OSError as exc:   # the one that runs does not answer: its members start as healthy
        log.warning("lb %s: state of the members not kept: %s", lb["id"], exc)
        (d / "servers.state").write_text(keep_state("", listeners))
    new = d / "haproxy.cfg.new"
    new.write_text(cfg)
    os.chmod(new, 0o600)  # may reference a TLS key path
    sh("haproxy", "-c", "-q", "-f", str(new))
    new.replace(d / "haproxy.cfg")   # what haproxy refuses never takes the place of what it runs
    ns = names(lb["id"])[0]
    cmd = ["ip", "netns", "exec", ns, "haproxy", "-D", "-f", str(d / "haproxy.cfg"), "-p", str(d / "haproxy.pid")]
    sh(*cmd, *(["-sf", str(pid)] if pid else []))
    _applied[lb["id"]], _raw[lb["id"]] = digest, {}
    for old in (*d.glob("*.pem"), *d.glob("*.list")):   # no key stays longer than it is used
        if str(old) not in files and str(old) not in cfg:
            old.unlink(missing_ok=True)
    log.info("lb %s: haproxy %s", lb["id"], "reloaded" if pid else "started")


# ── Two sides ─────────────────────────────────────────────────────────────────

def keepalived_cfg(lb: dict, d: Path) -> str:
    """Both start as BACKUP and nobody takes the VIP from one that works (nopreempt). haproxy gone: the other side takes it."""
    side, dev = lb["side"], names(lb["id"])[1]
    return f"""global_defs {{
    router_id {side['id']}
    script_user root
    enable_script_security
    vrrp_garp_master_refresh 30
}}
vrrp_script haproxy {{
    script "/bin/sh {d}/alive"
    interval 1
    timeout 2
    fall 2
    rise 1
}}
vrrp_instance vip {{
    state BACKUP
    nopreempt
    interface {dev}
    virtual_router_id 51
    priority {int(side['priority'])}
    advert_int 1
    unicast_src_ip {side['address']}
    unicast_peer {{
        {lb['peer']['address']}
    }}
    virtual_ipaddress {{
        {lb['vip_address']}/{int(lb['vip_prefix'])} dev {dev}
    }}
    track_script {{
        haproxy
    }}
}}
"""


def stop_keepalived(d: Path) -> None:
    """It says goodbye to the other side, which takes the address at once."""
    if pid := pid_of(d, "keepalived"):
        sh("kill", str(pid), ok=True)
        for _ in range(50):
            if not pid_of(d, "keepalived"):
                break
            time.sleep(0.1)
        else:
            raise RuntimeError("keepalived does not stop")
    (d / "keepalived.cfg").unlink(missing_ok=True)


def has_vip(lb: dict) -> bool | None:
    """Whether this side has the address; None when there is only one."""
    return f"{lb['vip_address']}/{lb['vip_prefix']}" in addresses(*names(lb["id"])) if lb.get("side") else None


def apply_side(lb: dict) -> None:
    """Keep keepalived running, next to a haproxy that runs."""
    if not lb.get("side"):
        return
    d, ns = ROOT / lb["id"], names(lb["id"])[0]
    asked = lb.get("give_away")
    if asked and _yielded.get(lb["id"]) != asked:
        _yielded[lb["id"]] = asked
        if has_vip(lb):
            log.info("lb %s: gives the address away", lb["id"])
            stop_keepalived(d)
    cfg, path, pid = keepalived_cfg(lb, d), d / "keepalived.cfg", pid_of(d, "keepalived")
    if not pid or not path.exists() or path.read_text() != cfg:
        _write(str(d / "alive"), f"kill -0 $(cat {d}/haproxy.pid)\n")
        _write(str(path), cfg)
        if pid:
            sh("kill", "-HUP", str(pid))
        else:
            sh("ip", "netns", "exec", ns, "keepalived", "--vrrp", "-f", str(path), "-p", str(d / "keepalived.pid"), "-r", str(d / "vrrp.pid"))
        log.info("lb %s: keepalived %s", lb["id"], "reloaded" if pid else "started")


def remove_lb(lb_id: str) -> None:
    ns, dev = names(lb_id)
    dirs_to_remove = []
    if ROOT.exists():
        d_exact = ROOT / lb_id
        if d_exact.exists():
            dirs_to_remove.append(d_exact)
        else:
            for d in ROOT.glob("*"):
                if d.is_dir() and d.name.startswith(lb_id[:8]):
                    dirs_to_remove.append(d)

    for d in dirs_to_remove:
        for what in ("keepalived", "haproxy"):
            if pid := pid_of(d, what):
                sh("kill", str(pid), ok=True)
        for f in d.glob("*"):
            f.unlink(missing_ok=True)
        d.rmdir()

    sh("ovs-vsctl", "--if-exists", "del-port", "br-int", dev, ok=True)
    sh("ip", "netns", "del", ns, ok=True)

    for of in (_applied, _yielded, _unsent, _raw):
        for k in [k for k in of if k.startswith(lb_id[:8])]:
            of.pop(k)
    log.info("lb %s: removed", lb_id)


def ask(lb_id: str, command: str) -> str:
    """What haproxy answers on its socket."""
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(5)
    try:
        s.connect(str(ROOT / lb_id / "stats.sock"))
        s.sendall(f"{command}\n".encode())
        buf = b""
        while chunk := s.recv(65536):
            buf += chunk
    finally:
        s.close()
    return buf.decode()


def read_stats(lb_id: str) -> list[dict]:
    """The rows of haproxy's `show stat`: one of each frontend, backend and server."""
    return list(csv.DictReader(io.StringIO(ask(lb_id, "show stat").removeprefix("# "))))


def member_status(rows: list[dict]) -> dict[str, str]:
    """member id -> ONLINE|OFFLINE from haproxy's own health checks. Before the first one haproxy says UP and knows nothing, so such a member is left out."""
    out = {}
    for r in rows:
        if r["svname"].startswith("m_") and not (r["status"].startswith("UP") and r.get("check_status") in ("INI", "UNK")):
            if r["status"].startswith("UP") or r["status"] == "no check":
                out[r["svname"][2:]] = "ONLINE"
            elif r["status"].startswith("DOWN"):
                out[r["svname"][2:]] = "OFFLINE"
    return out


COLUMNS = {"total_connections": ("stot",), "requests": ("req_tot",), "bytes_in": ("bin",), "bytes_out": ("bout",)}
ERRORS = {"fe_": ("hrsp_5xx",), "m_": ("hrsp_5xx", "econ", "eresp")}   # of a listener: answers with a 5xx; of a member also connections that failed


def add_up(lb_id: str, rows: list[dict]) -> None:
    """What haproxy counted since the last time, for load-balancer-api, which keeps the totals: haproxy starts at zero at every reload."""
    total: dict[str, int] = {}
    first = lb_id not in _raw   # a new worker: the last one told what this haproxy counted until now
    seen = _raw.setdefault(lb_id, {})
    for r in rows:
        front = r["svname"] == "FRONTEND" and r["pxname"].startswith("fe_")
        if not front and not r["svname"].startswith("m_"):
            continue
        name, kind = (r["pxname"][3:], "fe_") if front else (r["svname"][2:], "m_")
        raw = {c: sum(int(r.get(x) or 0) for x in columns) for c, columns in {**COLUMNS, "errors": ERRORS[kind]}.items()}
        last, seen[name] = raw if first else seen.get(name, {}), raw
        mine = _unsent.setdefault(lb_id, {})
        for object_id in (name, lb_id) if front else (name,):
            have = mine.setdefault(object_id, dict.fromkeys((*raw, "active_connections"), 0))
            for c in raw:
                have[c] += max(raw[c] - last.get(c, 0), 0)
        mine[name]["active_connections"] = int(r.get("scur") or 0)
        if front:
            total["active_connections"] = total.get("active_connections", 0) + int(r.get("scur") or 0)
    if lb_id in _unsent.get(lb_id, {}):
        _unsent[lb_id][lb_id].update(total)


def count(lb_id: str) -> None:
    try:
        add_up(lb_id, read_stats(lb_id))
    except OSError:
        pass   # it does not run


def tell_statistics(api: str) -> None:
    if not _unsent:
        return
    r = requests.post(f"{api}/internal/lb-agent/{HOST}/statistics", json={"load_balancers": _unsent}, headers=internal_headers(), timeout=30)
    if r.status_code != 404:   # one of an older version does not want to know
        r.raise_for_status()
    _unsent.clear()


def measure(lb: dict, rows: list[dict], at: float) -> None:
    """A sample of an ALB. The counters start again when haproxy loads a new configuration."""
    fronts = [r for r in rows if r["svname"] == "FRONTEND" and r["pxname"].startswith("fe_")]
    members = member_status(rows)

    def total(column: str) -> int:
        return sum(int(r.get(column) or 0) for r in fronts)
    metrics = {"lb_connections": total("scur"), "lb_members_total": sum(r["svname"].startswith("m_") for r in rows), "lb_members_healthy": sum(s == "ONLINE" for s in members.values())}
    for metric, column in (("lb_requests", "req_tot"), ("lb_bytes_in", "bin"), ("lb_bytes_out", "bout"), ("lb_errors_5xx", "hrsp_5xx")):
        if (rate := rates.rate((lb["id"], metric), total(column), at)) is not None:
            metrics[metric] = rate
    samples.add("load_balancer", lb["id"], lb["project_id"], metrics, HOST)


def chassis_name() -> str:
    """This node's OVN chassis: the system-id ovn-controller registers with (not always the host name)."""
    global _chassis
    _chassis = _chassis or sh("ovs-vsctl", "--if-exists", "get", "Open_vSwitch", ".", "external_ids:system-id", ok=True).strip().strip('"')
    return _chassis


def present() -> set[str]:
    """The load balancers of which something is still here: a directory, or a namespace (that knows eight characters of the id)."""
    out = set(_applied) | {d.name for d in ROOT.glob("*") if d.is_dir()}
    for line in sh("ip", "netns", "list", ok=True).splitlines():
        ns = line.split()[0] if line.split() else ""
        if ns.startswith("qlb-") and not any(i.startswith(ns[4:]) for i in out):
            out.add(ns[4:])
    return out


def tell(api: str, applied: dict[str, dict], asked: list[str]) -> None:
    """Say what runs, when it changed or load-balancer-api waits for it."""
    global _told
    here = present()
    report = {"applied": applied, "running": sorted(here | {i for i in asked if any(i.startswith(h) for h in here)})}
    if report == _told and not asked:
        return
    r = requests.post(f"{api}/internal/lb-agent/{HOST}/report", json=report, headers=internal_headers(), timeout=30)
    if r.status_code != 404:   # one of an older version does not want to know
        r.raise_for_status()
    _told = report


def tick() -> None:
    api = catalog.url("load-balancer").rstrip("/")
    r = requests.get(f"{api}/internal/lb-agent/{HOST}", params={"reports": "true", "certificates": "fetch", "chassis": chassis_name(),
                                                                "standby": "true" if shutil.which("keepalived") else "false"}, headers=internal_headers(), timeout=10)
    r.raise_for_status()
    state = r.json()
    want = {x["lb"]["id"]: x for x in state["load_balancers"]}
    applied, standby = {}, {}
    for lb_id, x in want.items():
        error = None
        try:
            apply_lb(x["lb"], x["listeners"])
            apply_side(x["lb"])
        except Exception as exc:  # best-effort: one broken LB must not stop the others
            log.error("lb %s: %s", lb_id, exc)
            error = str(exc)[:400]
        active = has_vip(x["lb"])
        applied[lb_id] = {"revision": x["lb"].get("revision", 0), "error": error} | ({} if active is None else {"active": active})
        standby[lb_id] = active is False

    want_prefixes = {lb_id[:8] for lb_id in want}
    for lb_id in present():
        if lb_id[:8] not in want_prefixes:
            remove_lb(lb_id)
    tell(api, applied, state.get("deleting", []))

    global _measured
    changed, at = {}, time.monotonic()
    due = at - _measured >= SAMPLE_INTERVAL
    for lb_id, x in want.items():
        try:
            rows = read_stats(lb_id)
        except OSError:
            continue  # haproxy not up yet
        for mid, st in member_status(rows).items():
            if standby[lb_id]:   # the active side has the word; once it is this one, everything is news
                _reported.pop(mid, None)
            elif _reported.get(mid) != st:
                changed[mid] = st
        if due:
            add_up(lb_id, rows)
            if not standby[lb_id]:
                measure(x["lb"], rows, at)
    if due:
        _measured = at
        rates.forget(at - 10 * SAMPLE_INTERVAL)
        samples.flush()
        tell_statistics(api)
    if changed:
        requests.post(f"{api}/internal/lb-agent/{HOST}/members", json={"statuses": changed},
                      headers=internal_headers(), timeout=10).raise_for_status()
        _reported.update(changed)


class TickLoop:
    """Runs tick() and logs a failure that goes on once, not every INTERVAL: a node of a cloud without
    load-balancer-api would otherwise warn every 5 seconds for as long as it runs."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._failing_since: float | None = None
        self._last_warned = 0.0

    def step(self) -> None:
        try:
            tick()
        except Exception as exc:  # best-effort: API restarting or briefly unreachable; retry next tick
            now = self._clock()
            if self._failing_since is None:
                self._failing_since, self._last_warned = now, now
                log.warning("tick failed: %s", exc)
            elif now - self._last_warned >= WARN_REPEAT_SECONDS:
                self._last_warned = now
                log.warning("tick still failing for %ds: %s", now - self._failing_since, exc)
            else:
                log.debug("tick failed: %s", exc)
        else:
            if self._failing_since is not None:
                log.info("tick works again after %ds", self._clock() - self._failing_since)
                self._failing_since = None


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s  %(message)s")
    if not HOST:
        raise SystemExit("lb-worker: node_name is not set")
    ROOT.mkdir(parents=True, exist_ok=True)
    loop = TickLoop()
    while True:
        loop.step()
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
