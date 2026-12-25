"""The disks of file shares in Ceph, which any node can open, one at a time.

  fs-<share>            the share: an RBD image with ext4. It gets this name when its files are in place, so an image of this name is a whole one
  fs-<share>@<snap>     a snapshot
  fsnew-<share>         what is being made
  fsr-<share network>   what NFS-Ganesha remembers of its clients: with it they get their locks back after a move

Two nodes that write to one ext4 destroy it. So before this node opens an image, whoever has it open is cut off by Ceph (claim), and
that is only done after the API said again that the image is of this node. The exclusive lock of an image is no protection: the kernel
hands it over to whoever asks, also to a node that was cut off, once that is over. So it is not over for a year.
The functions are those of disks.py.
"""
import contextlib
import json
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

from shared.proc import run

from . import disks
from .disks import LONG, options, sh
from .plan import GB, tag

log = logging.getLogger("file-store-worker")
POOL = os.getenv("FILE_STORE_CEPH_POOL") or os.getenv("CEPH_POOL") or "volumes"
CONF = os.getenv("CEPH_CONF") or "/etc/ceph/ceph.conf"
USER, KEYRING = os.getenv("CEPH_USER", ""), os.getenv("CEPH_KEYRING", "")
OPTIONS = f"{disks.OPTIONS},errors=remount-ro,_netdev"   # _netdev: at a shutdown it is unmounted before the network goes
BLOCKED = 365 * 86400   # seconds. It is for one opening of one image: the node itself is not kept out of anything
RECOVERY_MB = 64
TASK = "cloudx.task"

mine: Callable[[str], bool] = lambda name: True   # main.py: whether the API still gives this image to this node
_known: dict[str, dict] = {}   # share id -> the tags and snapshots of its image, which only this node changes


def _cmd(tool: str, *args: str) -> list[str]:
    return [tool, "--conf", CONF, *(["--id", USER] if USER else []), *(["--keyring", KEYRING] if KEYRING else []), *args]


def rbd(*args: str, timeout: float | None = 60) -> str:
    p = run(_cmd("rbd", *args), check=False, timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"rbd {args[0]} failed: {(p.stderr or p.stdout).strip()[:300]}")
    return p.stdout


def img(name: str) -> str:
    return f"{POOL}/{name}"


def place(name: str) -> str:
    """Where an image is mounted, under the mount root."""
    kind, _, x = name.partition("-")
    return f"r-{x}" if kind == "fsr" else x


def room_gb() -> int:
    p = run(_cmd("ceph", "df", "--format", "json"), check=False, timeout=20)
    if p.returncode:
        raise RuntimeError(f"ceph df failed: {(p.stderr or '').strip()[:300]}")
    return next(x["stats"]["max_avail"] for x in json.loads(p.stdout)["pools"] if x["name"] == POOL) // 2 ** 30


# --- images

def mapped() -> dict[str, str]:
    """The images of this pool that this node has open: name -> block device. Asks the kernel, not Ceph."""
    return {d["name"]: d["device"] for d in json.loads(rbd("device", "list", "--format", "json") or "[]") if d["pool"] == POOL}


def device_mb(device: str) -> int:
    return int(Path(f"/sys/block/{device.rsplit('/', 1)[1]}/size").read_text()) // 2048


def image_mb(name: str) -> int | None:
    """None when there is no such image; that Ceph does not answer is another thing, and raises."""
    p = run(_cmd("rbd", "info", img(name), "--format", "json"), check=False, timeout=60)
    if p.returncode == 0:
        return json.loads(p.stdout)["size"] // 2 ** 20
    if p.returncode == 2 or "No such file" in (p.stderr or ""):
        return None
    raise RuntimeError(f"rbd info failed: {(p.stderr or '').strip()[:300]}")


def have(shares: list[dict]) -> dict[str, dict]:
    """The disks of these shares, named as disks.have names them. `state`: open, closed, or broken when its file system gave up."""
    res, at = {}, mapped()
    for s in shares:
        sid, name = s["id"], f"fs-{s['id']}"
        device, how = at.get(name), options(s["id"])
        if device and sid in _known:
            mb = device_mb(device)
        elif (mb := image_mb(name)) is None:
            _known.pop(sid, None)
            continue
        if sid not in _known:
            if how:   # a worker that died while it made a snapshot left it frozen
                sh("fsfreeze", "-u", str(disks.MOUNTS / sid), ok=True)
            meta = json.loads(rbd("image-meta", "list", img(name), "--format", "json") or "{}")
            _known[sid] = {"tags": [meta[TASK]] if TASK in meta else [],
                           "snaps": {x["name"]: x["size"] // 2 ** 20 for x in json.loads(rbd("snap", "ls", img(name), "--format", "json") or "[]")}}
        state = "closed" if not how else "open" if device and how.startswith("rw") else "broken"
        res[name] = {"mb": mb, "pool": POOL, "tags": _known[sid]["tags"], "state": state}
        res |= {f"fss-{x}": {"mb": size, "of": sid} for x, size in _known[sid]["snaps"].items()}
    return res


def claim(name: str) -> None:
    """Nobody else has the image open from now on. It is not open on this node."""
    status, locks = json.loads(rbd("status", img(name), "--format", "json")), json.loads(rbd("lock", "ls", img(name), "--format", "json") or "[]")
    others = {x["address"] for x in [*status.get("watchers", []), *locks]}
    if not others:
        return
    if not mine(name):
        raise RuntimeError(f"image {name} is not of this node any more")
    for address in sorted(others):
        log.warning("%s is open by %s: it is cut off", name, address)
        p = run(_cmd("ceph", "osd", "blocklist", "add", address, str(BLOCKED)), check=False, timeout=60)
        if p.returncode:
            raise RuntimeError(f"ceph osd blocklist failed: {(p.stderr or '').strip()[:300]}")


def device(name: str) -> str:
    """The block device of an image, which is this node's alone."""
    if there := mapped().get(name):
        return there
    claim(name)
    d = rbd("device", "map", img(name), "-o", "noshare").strip()   # noshare: a client of its own, so cutting it off cuts nothing else off
    # Asked after it is open and before anything is written: whoever gets the image after this answer sees this node on it, and cuts it off
    try:
        ours = mine(name)
    except Exception:
        rbd("device", "unmap", d)
        raise
    if not ours:
        rbd("device", "unmap", d)
        raise RuntimeError(f"image {name} is not of this node any more")
    return d


def _open(name: str, mode: int, how: str = OPTIONS) -> None:
    where = disks.MOUNTS / place(name)
    if not options(place(name)):
        d = device(name)
        disks.check(d, full=False)
        where.mkdir(parents=True, exist_ok=True)
        sh("mount", "-o", how, d, str(where))
        where.chmod(mode)


def mount(sid: str) -> None:
    _open(f"fs-{sid}", 0o777)


def close(name: str, lost: bool = False) -> None:
    """`lost`: it is another node's by now, so what is not written yet stays unwritten."""
    try:
        disks.umount(place(name))
    except RuntimeError:
        if not lost:
            raise
        sh("umount", "-l", str(disks.MOUNTS / place(name)))
    if d := mapped().get(name):
        try:
            rbd("device", "unmap", d)
        except RuntimeError:
            if not lost:
                raise
            rbd("device", "unmap", "-o", "force", d)
    _known.pop(place(name), None)
    with contextlib.suppress(OSError):   # an empty directory; one that is not, is not worth a failure
        (disks.MOUNTS / place(name)).rmdir()


def _drop(name: str) -> None:
    if image_mb(name) is not None:
        close(name, lost=True)
        claim(name)
        rbd("snap", "purge", img(name), "--no-progress")
        rbd("rm", img(name), "--no-progress", timeout=LONG)


def _wait_for(d: str, mb: int) -> None:
    """The kernel hears of a new size a moment later."""
    for _ in range(100):
        if device_mb(d) == mb:
            return
        time.sleep(0.1)
    raise RuntimeError(f"{d} does not get its new size")


def _new(new: str, mb: int) -> None:
    rbd("create", img(new), "--size", f"{mb}M", "--image-feature", "layering,exclusive-lock")
    sh("mkfs.ext4", "-q", "-E", "nodiscard", device(new))


def _name(new: str, name: str) -> None:
    rbd("device", "unmap", mapped()[new])
    rbd("rename", img(new), img(name))


# --- shares

def settle(sid: str, have: dict) -> bool:
    return False   # a rollback is not made of steps


def remove(sid: str) -> None:
    for name in (f"fsnew-{sid}", f"fs-{sid}"):
        _drop(name)


def create(s: dict) -> None:
    """A new share, empty or with the files of a snapshot."""
    sid, mb = s["id"], s["size_gb"] * GB
    new = f"fsnew-{sid}"
    _drop(new)   # what an earlier try left
    if s["snapshot_id"]:
        # ponytail: a copy, as on lvm: neither needs the other afterwards. A clone would be there at once, and hold the snapshot
        rbd("cp", f"{img('fs-' + s['snapshot_of'])}@{s['snapshot_id']}", img(new), "--no-progress", timeout=LONG)
        if image_mb(new) < mb:
            rbd("resize", img(new), "--size", f"{mb}M", "--no-progress")
        d = device(new)
        disks.check(d)
        sh("tune2fs", "-U", "random", d)   # ganesha does not export two file systems of one UUID
        sh("resize2fs", d, timeout=LONG)
    else:
        _new(new, mb)
    _name(new, f"fs-{sid}")


def extend(sid: str, size_gb: int, room_mb: int) -> None:
    mount(sid)
    d, mb = device(f"fs-{sid}"), size_gb * GB
    if device_mb(d) < mb:
        rbd("resize", img(f"fs-{sid}"), "--size", f"{mb}M", "--no-progress")
        _wait_for(d, mb)
    sh("resize2fs", d, timeout=LONG)


@disks.once("made smaller")
def shrink(sid: str, size_gb: int) -> None:
    """Not mounted."""
    d, mb = device(f"fs-{sid}"), size_gb * GB
    disks.cut(d, size_gb, lambda: rbd("resize", img(f"fs-{sid}"), "--size", f"{mb}M", "--allow-shrink", "--no-progress", timeout=LONG))
    _wait_for(d, mb)


@disks.once("put back to its snapshot")
def revert(sid: str, snap: str, task: str, room_mb: int) -> None:
    """Not mounted. The mark comes last: one that was not ended is done again from the start."""
    name = f"fs-{sid}"
    if snap not in _known[sid]["snaps"]:
        raise RuntimeError("the snapshot is not in Ceph")
    known = _known[sid]
    close(name)
    claim(name)
    rbd("snap", "rollback", f"{img(name)}@{snap}", "--no-progress", timeout=LONG)
    rbd("image-meta", "set", img(name), TASK, tag(task))
    _known[sid] = {**known, "tags": [tag(task)]}


def reopen(sid: str) -> None:
    """Its file system gave up, for one because Ceph was away for too long, or took this node for dead."""
    close(f"fs-{sid}", lost=True)
    mount(sid)


def snapshot(sid: str, snap: str, room_mb: int) -> None:
    """While the share is in use: its writes wait until the files on the disk are whole and the snapshot is made."""
    where = str(disks.MOUNTS / sid)
    sh("fsfreeze", "-f", where)
    try:
        rbd("snap", "create", f"{img('fs-' + sid)}@{snap}", "--no-progress")
    finally:
        sh("fsfreeze", "-u", where)
    _known[sid]["snaps"][snap] = device_mb(device(f"fs-{sid}"))


def drop(name: str, have: dict) -> None:
    """A snapshot."""
    if name in have:
        of, snap = have[name]["of"], name.removeprefix("fss-")
        rbd("snap", "rm", f"{img('fs-' + of)}@{snap}", "--no-progress", timeout=LONG)
        _known[of]["snaps"].pop(snap, None)


# --- the memory of ganesha

def open_recovery(nid: str) -> None:
    name = f"fsr-{nid}"
    if options(place(name)):
        return
    if image_mb(name) is None:
        _drop(f"fsnew-r-{nid}")
        _new(f"fsnew-r-{nid}", RECOVERY_MB)
        _name(f"fsnew-r-{nid}", name)
    _open(name, 0o700, f"{OPTIONS},dirsync")   # a client whose name was not on the disk in a crash loses its locks


def remove_recovery(nid: str) -> None:
    for name in (f"fsnew-r-{nid}", f"fsr-{nid}"):
        _drop(name)
