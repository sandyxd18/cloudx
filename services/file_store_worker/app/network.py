"""One share network on this node: a namespace that has its address, and the NFS-Ganesha or the Samba (smb.py) that listens in it."""
import contextlib
import hashlib
import ipaddress
import json
import logging
import os
import shutil
import time
from pathlib import Path

from shared.ganesha_cfg import refused, render
from shared.proc import run

from . import ceph, disks, smb
from .disks import sh

log = logging.getLogger("file-store-worker")
STATE = Path(os.getenv("FILE_STORE_STATE_DIR", "/var/lib/cloudx/fs-state"))
WAIT = 10.0   # seconds ganesha gets to read its config
SETTLE = 0.5  # it logs what it refused right after it logs that it is done
LOG_MAX = 20 * 2 ** 20

_applied: dict[str, str] = {}  # share network id -> sha of the config ganesha is running
_made: set[str] = set()        # the namespaces this process has set up
_held: dict[str, str] = {}     # share network id -> the addresses whose NFS packets are dropped, as this process set it


def names(nid: str) -> tuple[str, str]:
    return f"qfs-{nid[:8]}", f"fs{nid[:8]}"


def in_place(n: dict) -> bool:
    ns, dev = names(n["id"])
    p = run(["ip", "-n", ns, "-j", "addr", "show", "dev", dev], check=False)
    try:
        [link] = [x for x in json.loads(p.stdout or "[]") if x]
        return (p.returncode == 0 and link["address"] == n["mac"].lower() and "UP" in link["flags"]
                and any((a["local"], a["prefixlen"]) == (n["ip"], n["prefix"]) for a in link["addr_info"]))
    except (ValueError, KeyError):
        return False


def ensure_netns(n: dict) -> None:
    if n["id"] in _made and in_place(n):
        return
    ns, dev = names(n["id"])
    if ns not in sh("ip", "netns", "list", ok=True):
        sh("ip", "netns", "add", ns)
    sh("ovs-vsctl", "--may-exist", "add-port", "br-int", dev, "--", "set", "Interface", dev, "type=internal",
       f"external_ids:iface-id={n['port_name']}", f"external_ids:cloudx_fs={n['id']}")
    if run(["ip", "link", "show", dev], check=False).returncode == 0:  # still in the root namespace
        sh("ip", "link", "set", dev, "netns", ns)
    x = ["ip", "netns", "exec", ns, "ip"]
    sh(*x, "link", "set", dev, "address", n["mac"])
    sh(*x, "addr", "replace", f"{n['ip']}/{n['prefix']}", "dev", dev)
    sh(*x, "link", "set", dev, "up")
    sh(*x, "link", "set", "lo", "up")
    if n.get("gateway"):
        sh(*x, "route", "replace", "default", "via", n["gateway"])
    _made.add(n["id"])


def running(nid: str) -> bool:
    return (pid_of(STATE / nid) or smb.pid_of(STATE / nid)) is not None


def in_ceph() -> list[str]:
    """The share networks of ceph that this node has, or had before a restart."""
    return [d.parent.name for d in STATE.glob("*/ceph")]


def recovery(n: dict) -> Path:
    """Where ganesha writes down its clients: beside the shares, so that it goes where they go."""
    return disks.MOUNTS / ceph.place(f"fsr-{n['id']}") if n.get("share_type") == "ceph" else STATE / n["id"] / "recovery"


def speaks_smb(n: dict) -> bool:
    return n.get("protocol") == "smb"


def hold(n: dict, shares: list[dict]) -> None:
    """Whoever may mount one of these shares gets no answer until the next call without them. While ganesha does not have a share
    it calls its files stale, and a program that has one open then fails until it opens it again; without an answer it waits.
    Samba does the same in other words."""
    who = ", ".join(str(c) for c in ipaddress.collapse_addresses(ipaddress.ip_network(r["to"]) for s in shares for r in s["rules"]))
    if _held.get(n["id"]) == who:
        return
    rules = "add table inet cloudx\ndelete table inet cloudx\n"
    if who:
        rules += f"table inet cloudx {{\n chain input {{\n type filter hook input priority 0;\n ip saddr {{ {who} }} tcp dport {445 if speaks_smb(n) else 2049} drop\n }}\n}}\n"
    p = run(["ip", "netns", "exec", names(n["id"])[0], "nft", "-f", "-"], check=False, input=rules)
    if p.returncode == 0:
        _held[n["id"]] = who
    elif who:   # then its clients do get errors
        log.warning("share network %s: clients are not held: %s", n["id"], (p.stderr or "").strip()[:300])
    else:
        raise RuntimeError(f"nft failed: {(p.stderr or '').strip()[:300]}")


def is_ganesha(pid: int) -> bool:
    """A pid file survives a reboot, and then its number may be that of any program."""
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip() == "ganesha.nfsd"
    except OSError:
        return False


def pid_of(d: Path) -> int | None:
    try:
        pid = int((d / "ganesha.pid").read_text().split()[0])
        return pid if is_ganesha(pid) else None
    except (OSError, ValueError, IndexError):
        return None


def once_each(d: Path) -> None:
    """The names of the clients, before ganesha reads them. When the last one died while it waited for its clients, those that were
    back already are in both of its lists: it would count them twice, wait for the second ones, and take no new files until GRACE ends."""
    for old in d.glob("v4old/*/*"):
        if (d / "v4recov" / old.relative_to(d / "v4old")).is_dir():
            with contextlib.suppress(OSError):   # a long name is a path of several directories; it is left as it is
                old.rmdir()


def tell_ganesha(n: dict, d: Path, cfg: str) -> set[str]:
    """Start ganesha or make it read its config again (SIGHUP); returns the shares it refused. It has no parse-only mode and
    signals no result: its log says when it is done and which blocks were wrong."""
    logfile, pid = d / "ganesha.log", pid_of(d)
    if logfile.exists() and logfile.stat().st_size > LOG_MAX:   # ganesha appends to it, and goes on at the new end
        shutil.copyfile(logfile, d / "ganesha.log.1")
        os.truncate(logfile, 0)
    seen = logfile.stat().st_size if logfile.exists() else 0
    if pid:
        sh("kill", "-HUP", str(pid))
    else:
        once_each(recovery(n))
        sh("ip", "netns", "exec", names(n["id"])[0], "ganesha.nfsd", "-f", str(d / "ganesha.conf"), "-p", str(d / "ganesha.pid"),
           "-L", str(logfile), "-N", "NIV_EVENT")
    done, end = "Reread exports complete" if pid else "NFS SERVER INITIALIZED", time.monotonic() + WAIT
    while done not in new_text(logfile, seen):
        if time.monotonic() > end:
            raise RuntimeError(f"ganesha did not {'reload' if pid else 'start'} in {WAIT:.0f} s, see {logfile}")
        time.sleep(0.1)
    time.sleep(SETTLE)
    log.info("share network %s: ganesha %s", n["id"], "reloaded" if pid else "started")
    return refused(cfg, new_text(logfile, seen))


def new_text(f: Path, seen: int) -> str:
    if not f.exists():
        return ""
    with f.open("rb") as fh:
        fh.seek(seen)
        return fh.read().decode(errors="replace")


def serve(n: dict, shares: list[dict]) -> set[str]:
    """Exactly these shares are there for clients; returns those that the server refuses."""
    d = STATE / n["id"]
    d.mkdir(parents=True, exist_ok=True)
    if n.get("share_type") == "ceph":
        (d / "ceph").touch()
    if speaks_smb(n):
        smb.apply(n, shares, d, names(n["id"])[0])
        return set()
    return apply_ganesha(n, shares)


def apply_ganesha(n: dict, shares: list[dict]) -> set[str]:
    """Write the config atomically and have ganesha use it; returns the shares it does not export. The config is rendered only
    from validated CIDRs, levels and UUIDs."""
    d = STATE / n["id"]
    (recovery(n) / "v4recov").mkdir(parents=True, exist_ok=True)
    cfg = render(n["ip"], [{"id": s["id"], "path": str(disks.MOUNTS / s["id"]), "rules": s["rules"], "export_id": s["export_id"]}
                           for s in shares], recovery=str(recovery(n)), scope=f"cloudx-{n['id']}")
    digest = hashlib.sha256(cfg.encode()).hexdigest()
    if _applied.get(n["id"]) == digest and pid_of(d):
        return set()
    new = d / "ganesha.conf.new"
    new.write_text(cfg)
    new.replace(d / "ganesha.conf")
    # a second time, because a reload adds the new exports before it drops the old ones: one can be in the way of the other
    bad = tell_ganesha(n, d, cfg) and tell_ganesha(n, d, cfg)
    if bad:
        log.error("share network %s: ganesha refuses to export %s", n["id"], ", ".join(sorted(bad)))
        _applied.pop(n["id"], None)   # asked again in the next round
    else:
        _applied[n["id"]] = digest
    return bad


def stop(nid: str) -> None:
    d = STATE / nid
    if pid := pid_of(d):
        sh("kill", "-KILL", str(pid), ok=True)   # it keeps nothing to itself that a client was told is written
        for _ in range(100):
            if not pid_of(d):
                break
            time.sleep(0.1)
        else:
            raise RuntimeError(f"ganesha of share network {nid} does not end")
    ns, dev = names(nid)
    if (d / "smb").exists():
        smb.kill(ns)
        smb.forget(nid)
    sh("ovs-vsctl", "--if-exists", "del-port", "br-int", dev, ok=True)
    sh("ip", "netns", "del", ns, ok=True)
    if d.exists():
        shutil.rmtree(d)
    _applied.pop(nid, None)
    _held.pop(nid, None)
    _made.discard(nid)
