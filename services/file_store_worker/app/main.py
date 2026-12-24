"""file-store-worker: serves the NFS shares of this node.

Per share network it keeps:
  netns qfs-<id>   holding an OVS internal port on br-int whose iface-id is the share network's OVN port, so the port IP
                   (the mount target) answers from inside the namespace and OVN ACLs see the real client address;
  ganesha.nfsd     NFSv4 only, no rpcbind, bound to that IP, config rendered by shared.ganesha_cfg.
Per share: LV fs-<id> in the volume group, ext4, mounted under the mount root and exported at its UUID.
It polls file-store-api (/internal/fs-agent/<host>) and reconciles idempotently.
ponytail: poll every 5s; one ganesha per share network; a failed config keeps the previous one running.
"""
from __future__ import annotations

from shared.config import load_service_config

load_service_config("file-store-worker")

import hashlib
import logging
import os
import time
from pathlib import Path

import requests
from shared import catalog
from shared.ganesha_cfg import refused, render
from shared.internal import internal_headers
from shared.proc import run

from .plan import plan

log = logging.getLogger("file-store-worker")
HOST = os.getenv("FILE_STORE_HOST") or os.getenv("NODE_NAME", "")
VG = os.getenv("FILE_STORE_VG", "vg-cloudx")
MOUNTS = Path(os.getenv("FILE_STORE_MOUNT_ROOT", "/var/lib/cloudx/fs"))
STATE = Path(os.getenv("FILE_STORE_STATE_DIR", "/var/lib/cloudx/fs-state"))
INTERVAL = int(os.getenv("FILE_STORE_WORKER_INTERVAL", "5"))
WAIT = 10.0   # seconds ganesha gets to read its config
SETTLE = 0.5  # it logs what it refused right after it logs that it is done

_applied: dict[str, str] = {}  # share network id -> sha of the config ganesha is running

def sh(*cmd: str, ok: bool = False) -> str:
    p = run(list(cmd), check=False, timeout=120)
    if p.returncode and not ok:
        raise RuntimeError(f"{' '.join(cmd[:4])} failed: {(p.stderr or p.stdout).strip()[:200]}")
    return p.stdout

def names(nid: str) -> tuple[str, str]:
    return f"qfs-{nid[:8]}", f"fs{nid[:8]}"

def lv(sid: str) -> str:
    return f"/dev/{VG}/fs-{sid}"

def ensure_netns(n: dict) -> None:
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

def tell_ganesha(n: dict, d: Path, cfg: str) -> set[str]:
    """Start ganesha or make it read its config again (SIGHUP); returns the shares it refused. It has no parse-only mode and
    signals no result: its log says when it is done and which blocks were wrong."""
    logfile, pid = d / "ganesha.log", pid_of(d)
    seen = logfile.stat().st_size if logfile.exists() else 0
    if pid:
        sh("kill", "-HUP", str(pid))
    else:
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

def apply_ganesha(n: dict, shares: list[dict]) -> set[str]:
    """Write the config atomically and have ganesha use it; returns the shares it does not export. The config is rendered only
    from validated CIDRs, levels and UUIDs."""
    d = STATE / n["id"]
    d.mkdir(parents=True, exist_ok=True)
    cfg = render(n["ip"], [{"id": s["id"], "path": str(MOUNTS / s["id"]), "rules": s["rules"], "export_id": s["export_id"]}
                           for s in shares])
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

def stop_network(nid: str) -> None:
    d = STATE / nid
    pid = pid_of(d)
    if pid:
        sh("kill", str(pid), ok=True)
    ns, dev = names(nid)
    sh("ovs-vsctl", "--if-exists", "del-port", "br-int", dev, ok=True)
    sh("ip", "netns", "del", ns, ok=True)
    if d.exists():
        for f in d.glob("*"):
            f.unlink(missing_ok=True)
        d.rmdir()
    _applied.pop(nid, None)

def have() -> dict[str, dict]:
    # -S, not a positional VG: cloudx.conf's lvm_vg_name lands in the environment as LVM_VG_NAME, which LVM reads as its
    # default VG and then takes a bare "vg-cloudx" argument for an LV name.
    out = sh("lvs", "--noheadings", "--nosuffix", "--units", "g", "-o", "lv_name,lv_size", "-S", f"vg_name={VG}")
    res = {}
    for ln in out.splitlines():
        f = ln.split()
        if len(f) == 2 and f[0].startswith("fs-"):
            res[f[0][3:]] = {"size_gb": int(float(f[1]))}
    if not res and not sh("vgs", "--noheadings", "-o", "vg_name", "-S", f"vg_name={VG}").strip():
        raise RuntimeError(f"volume group {VG} not found")   # lvs succeeds and lists nothing then: not the same as no shares
    return res

def ensure_mounted(sid: str) -> None:
    m = MOUNTS / sid
    m.mkdir(parents=True, exist_ok=True)
    if run(["findmnt", "-n", str(m)], check=False).returncode:
        sh("mount", lv(sid), str(m))
        m.chmod(0o777)  # ponytail: 0777 root, access is enforced by IP rules + Root_Squash; per-share UID mapping if needed

def do(act: tuple, want: dict[str, dict], present: dict[str, dict]) -> None:
    """Run one action and keep `present` (the disks of this node) up to date."""
    kind, sid = act[0], act[1]
    if kind == "create":
        sh("lvcreate", "-y", "-L", f"{want[sid]['size_gb']}G", "-n", f"fs-{sid}", VG)
        present[sid] = {"size_gb": want[sid]["size_gb"]}
        sh("mkfs.ext4", "-q", lv(sid))
        ensure_mounted(sid)
        return
    if kind == "extend":
        ensure_mounted(sid)
        if act[2] > present[sid]["size_gb"]:
            sh("lvextend", "-L", f"{act[2]}G", lv(sid))
            present[sid] = {"size_gb": act[2]}
        sh("resize2fs", lv(sid))
        return
    m = MOUNTS / sid  # delete
    if run(["findmnt", "-n", str(m)], check=False).returncode == 0:
        sh("umount", str(m))
    if Path(lv(sid)).exists():
        sh("lvremove", "-f", lv(sid))
    if m.exists():
        m.rmdir()
    present.pop(sid, None)

def reconcile_network(n: dict, shares: list[dict], present: dict[str, dict], report: dict) -> None:
    if n["status"] == "deleting":
        if shares:
            return
        stop_network(n["id"])
        report["share_networks"][n["id"]] = "deleted"
        return
    if n["status"] == "error":
        return
    ensure_netns(n)
    failed = set()
    want = {s["id"]: s for s in shares if s["status"] in ("creating", "extending", "deleting") or s["id"] in present}
    for act in plan(want, present):
        try:
            do(act, want, present)
            if act[0] == "delete":
                report["shares"][act[1]] = "deleted"
        except Exception as exc:  # best-effort: one broken share must not stop the others
            log.error("share %s %s: %s", act[1], act[0], exc)
            failed.add(act[1])
    serving = []
    for s in shares:   # what mounts is served, also a share that could not grow
        if s["id"] in present and s["status"] != "deleting":
            try:
                ensure_mounted(s["id"])
                serving.append(s)
            except Exception as exc:  # best-effort: the others keep being served, with the rules their owners want now
                log.error("share %s: %s", s["id"], exc)
                failed.add(s["id"])
    report["shares"] |= dict.fromkeys(failed, "error")
    try:
        bad = apply_ganesha(n, serving)
    except RuntimeError as exc:
        log.error("share network %s: ganesha not applied: %s", n["id"], exc)
        return
    for s in serving:
        report["shares"][s["id"]] = "error" if s["id"] in bad | failed else "available"
    if n["status"] == "creating":
        report["share_networks"][n["id"]] = "active"

def tick() -> None:
    api = catalog.url("file-store").rstrip("/")
    r = requests.get(f"{api}/internal/fs-agent/{HOST}", headers=internal_headers(), timeout=10)
    r.raise_for_status()
    state = r.json()
    if any("export_id" not in s for s in state["shares"]):
        raise RuntimeError("file-store-api is older than this worker: its shares have no export numbers")
    present = have()   # when this fails nothing is changed: "no disks" would take every export away
    report: dict = {"share_networks": {}, "shares": {}}
    for n in state["share_networks"]:
        mine = [s for s in state["shares"] if s["share_network_id"] == n["id"]]
        try:
            reconcile_network(n, mine, present, report)
        except Exception as exc:  # best-effort: one broken share network must not stop the others
            log.error("share network %s: %s", n["id"], exc)
            if n["status"] == "creating":
                report["share_networks"][n["id"]] = "error"
    report["shares"] = {k: v for k, v in report["shares"].items()
                        if next((s["status"] for s in state["shares"] if s["id"] == k), None) != v}
    if report["shares"] or report["share_networks"]:
        requests.post(f"{api}/internal/fs-agent/{HOST}/report", json=report, headers=internal_headers(),
                      timeout=10).raise_for_status()

def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(name)s] %(levelname)s  %(message)s")
    if not HOST:
        raise SystemExit("file-store-worker: file_store_host is not set")
    STATE.mkdir(parents=True, exist_ok=True)
    MOUNTS.mkdir(parents=True, exist_ok=True)
    while True:
        try:
            tick()
        except Exception as exc:  # best-effort: API restarting or briefly unreachable; retry next tick
            log.warning("tick failed: %s", exc)
        time.sleep(INTERVAL)

if __name__ == "__main__":
    main()
