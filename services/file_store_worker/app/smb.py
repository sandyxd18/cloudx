"""The Samba of one share network, in the same namespace that NFS-Ganesha would have, and with its whole state in <state>/<id>/smb.

It has one account, whose password the API made and of which only the hash gets here. Any node can start it anew from that.
"""
import logging
import os
import pwd
import shutil
import time
from pathlib import Path

from shared.proc import run
from shared.smb_cfg import USER, lost, render, user_of

from . import disks
from .disks import sh

log = logging.getLogger("file-store-worker")
WAIT = 10.0   # seconds it gets to listen

_applied: dict[str, tuple[str, str]] = {}   # share network id -> the config and the hash that samba has


def is_smbd(pid: int) -> bool:
    """A pid file survives a reboot, and then its number may be that of any program."""
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip() == "smbd"
    except OSError:
        return False


def pid_of(d: Path) -> int | None:
    try:
        pid = int((d / "smb/run/smbd.pid").read_text().split()[0])
        return pid if is_smbd(pid) else None
    except (OSError, ValueError, IndexError):
        return None


def account() -> int:
    """The number of the account that everybody signs in as. It owns nothing."""
    try:
        return pwd.getpwnam(USER).pw_uid
    except KeyError:
        run(["useradd", "--system", "--no-create-home", "--no-user-group", "--gid", "nogroup", "--shell", "/usr/sbin/nologin", USER])
        return pwd.getpwnam(USER).pw_uid


def _password(d: Path, digest: str) -> None:
    new = d / "private/new"
    with open(os.open(new, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(f"{USER}:{account()}:{'X' * 32}:{digest}:[U          ]:LCT-{int(time.time()):08X}:\n")
    try:
        sh("pdbedit", "-s", str(d / "smb.conf"), "-i", f"smbpasswd:{new}", "-e", f"tdbsam:{d / 'private/passdb.tdb'}")
    finally:
        new.unlink()
    with open(os.open(d / "private/hash", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(digest)


def _start(ns: str, d: Path, digest: str) -> None:
    kill(ns)   # children of one that died
    shutil.rmtree(d / "run", ignore_errors=True)   # it keeps the numbers of accounts there, which are others in a new password file
    shutil.rmtree(d / "private", ignore_errors=True)
    (d / "run/nc").mkdir(parents=True)
    (d / "private").mkdir(mode=0o700)
    _password(d, digest)
    sh("ip", "netns", "exec", ns, "smbd", "-D", "-s", str(d / "smb.conf"))
    end = time.monotonic() + WAIT
    while not run(["ip", "netns", "exec", ns, "ss", "-Hlnt", "sport = :445"], check=False).stdout.strip():
        if time.monotonic() > end:
            raise RuntimeError(f"samba did not start in {WAIT:.0f} s, see {d}/smb.log")
        time.sleep(0.1)


def _peers(ns: str) -> set[str]:
    out = run(["ip", "netns", "exec", ns, "ss", "-Hnt", "state", "established", "sport = :445"], check=False).stdout
    return {line.split()[-1].rsplit(":", 1)[0].strip("[]").removeprefix("::ffff:") for line in out.splitlines() if line.strip()}


def apply(n: dict, shares: list[dict], state: Path, ns: str) -> None:
    """Samba has exactly these shares. Nobody notices who loses nothing by it; the others are cut off, and may come back to what is left."""
    d, digest = state / "smb", n["smb_hash"]
    d.mkdir(parents=True, exist_ok=True)
    conf, up = render(n, [{**s, "path": str(disks.MOUNTS / s["id"])} for s in shares], str(d)), pid_of(state)
    if up and _applied.get(n["id"]) == (conf, digest):
        return
    _applied.pop(n["id"], None)
    file = d / "smb.conf"
    old = file.read_text() if up else ""
    same_password = up and (d / "private/hash").read_text() == digest
    (d / "users").write_text(f"{USER} = {user_of(n['id'])}\n")
    if conf != old:
        new = d / "smb.conf.new"
        new.write_text(conf)
        new.replace(file)
    if not up:
        _start(ns, d, digest)
        log.info("share network %s: samba started", n["id"])
    else:
        gone = lost(old, conf, _peers(ns))
        if not same_password:
            _password(d, digest)
            gone = _peers(ns)
        if conf != old:
            sh("smbcontrol", "-s", str(file), "smbd", "reload-config")
        for address in sorted(gone):
            sh("smbcontrol", "-s", str(file), "smbd", "kill-client-ip", address)
        log.info("share network %s: samba reloaded", n["id"])
    _applied[n["id"]] = (conf, digest)


def kill(ns: str) -> None:
    """Every process of the namespace. What a client was told is on the disk is there."""
    for _ in range(100):
        pids = run(["ip", "netns", "pids", ns], check=False).stdout.split()
        if not pids:
            return
        sh("kill", "-KILL", *pids, ok=True)
        time.sleep(0.1)
    raise RuntimeError(f"samba in {ns} does not end")


def forget(nid: str) -> None:
    _applied.pop(nid, None)
