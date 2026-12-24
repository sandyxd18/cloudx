"""The disks of file shares of the type lvm, in the volume group of this node, and what those in Ceph (ceph.py) have in common with them.

  fsp-<share>  a thin pool for one share: room for its files and for all its snapshots, taken in full
  fs-<share>   the share: ext4 in that pool. It gets this name when its files are in place, so a disk of this name is a whole one
  fss-<snap>   a snapshot, read-only, in the pool of its share
  fsnew-, fsold-<share>   what is being made, and what a revert replaces
  fsx-<share>  the disk of a share made before 2.0 (not thin), once it has a snapshot: its files are read from here until they change

A pool does not get smaller, so what a smaller share or a deleted snapshot frees is for the next snapshots of the share.
"""
import logging
import os
import time
from pathlib import Path

from shared.proc import run

from .plan import GB, meta_mb, no_room, tag

log = logging.getLogger("file-store-worker")
VG = os.getenv("FILE_STORE_VG", "vg-cloudx")
MOUNTS = Path(os.getenv("FILE_STORE_MOUNT_ROOT", "/var/lib/cloudx/fs"))
OPTIONS = "nosuid,nodev,noexec"   # what clients put in a share does nothing on this node
CHUNK = "256K"
LONG = None   # copies and file system checks: as long as they take


class Refused(RuntimeError):
    """The share stays as it was; the text is for its owner."""


class Damaged(RuntimeError):
    """The file system has errors that need a person: not served meanwhile."""


def sh(*cmd: str, ok: bool = False, timeout: float | None = 120) -> str:
    p = run(list(cmd), check=False, timeout=timeout)
    if p.returncode and not ok:
        raise RuntimeError(f"{' '.join(cmd[:4])} failed: {(p.stderr or p.stdout).strip()[:300]}")
    return p.stdout


def dev(name: str) -> str:
    return f"/dev/{VG}/{name}"


def have(shares: list[dict] | None = None) -> dict[str, dict]:
    """The disks of file shares on this node, by name, whatever the share."""
    # -S, not a positional VG: cloudx.conf's lvm_vg_name lands in the environment as LVM_VG_NAME, which LVM reads as its
    # default VG and then takes a bare "vg-cloudx" argument for an LV name.
    out = sh("lvs", "--noheadings", "--nosuffix", "--units", "m", "--separator", "|", "-o", "lv_name,lv_size,pool_lv,lv_tags,lv_metadata_size", "-S", f"vg_name={VG}")
    res = {}
    for ln in out.splitlines():
        f = ln.strip().split("|")
        if len(f) == 5 and f[0].startswith(("fs-", "fsp-", "fss-", "fsnew-", "fsold-", "fsx-")):
            res[f[0]] = {"mb": int(float(f[1])), "pool": f[2], "tags": f[3].split(",") if f[3] else [], "meta": int(float(f[4] or 0))}
    if not res and not sh("vgs", "--noheadings", "-o", "vg_name", "-S", f"vg_name={VG}").strip():
        raise RuntimeError(f"volume group {VG} not found")   # lvs succeeds and lists nothing then: not the same as no shares
    return res


def room_gb() -> int:
    free = sh("vgs", "--noheadings", "--nosuffix", "--units", "g", "-o", "vg_free", "-S", f"vg_name={VG}").strip()
    if not free:
        raise RuntimeError(f"volume group {VG} not found")
    return int(float(free))


# --- mounts

def options(sid: str) -> str:
    """How the share is mounted, "" when it is not."""
    p = run(["findmnt", "-n", "-o", "OPTIONS", str(MOUNTS / sid)], check=False)
    return p.stdout.strip() if p.returncode == 0 else ""


def mount(sid: str) -> None:
    m, now = MOUNTS / sid, options(sid)
    if not now:
        m.mkdir(parents=True, exist_ok=True)
        sh("mount", "-o", OPTIONS, dev(f"fs-{sid}"), str(m))
        m.chmod(0o777)  # ponytail: 0777 root, access is enforced by IP rules + Root_Squash; per-share UID mapping if needed
    elif "nosuid" not in now:   # mounted by a worker of 1.0
        sh("mount", "-o", f"remount,{OPTIONS}", str(m))


def umount(sid: str, tries: int = 10) -> None:
    """Ganesha lets go of a share a moment after its config is without it."""
    while options(sid):
        try:
            return void(sh("umount", str(MOUNTS / sid)))
        except RuntimeError:
            tries -= 1
            if not tries:
                raise
            time.sleep(0.5)


def void(_) -> None:
    return None


def used_bytes(sid: str) -> int:
    v = os.statvfs(MOUNTS / sid)
    return (v.f_blocks - v.f_bfree) * v.f_frsize


# --- disks

def drop(name: str, disks: dict) -> None:
    if name in disks:
        sh("lvremove", "-y", "-q", dev(name))


def rename(old: str, new: str) -> None:
    sh("lvrename", VG, old, new)


def make_pool(sid: str, mb: int) -> None:
    sh("lvcreate", "-y", "-q", "--type", "thin-pool", "-L", f"{mb}M", "--poolmetadatasize", f"{meta_mb(mb)}M", "--poolmetadataspare", "n",
       "-c", CHUNK, "-Zy", "-n", f"fsp-{sid}", VG)


def grow_pool(sid: str, mb: int, disks: dict) -> None:
    # two commands: one for both that has no room for the data still takes the metadata, again with every try
    pool = disks[f"fsp-{sid}"]
    if mb > pool["mb"]:
        sh("lvextend", "-q", "-L", f"{mb}M", dev(f"fsp-{sid}"))
    if (more := meta_mb(max(mb, pool["mb"])) - pool["meta"]) > 0:
        sh("lvextend", "-q", "--poolmetadatasize", f"+{more}M", dev(f"fsp-{sid}"))


def check(device: str, full: bool = True) -> None:
    """A full check, which resize2fs asks for; otherwise it is read only when it was not closed well. 1: it found something and repaired it."""
    p = run(["e2fsck", "-fp" if full else "-p", device], check=False, timeout=LONG)
    if p.returncode & 8:   # not checked at all, for one because a command of before a restart of the worker still works on it
        raise RuntimeError(f"e2fsck failed: {(p.stderr or p.stdout).strip()[:300]}")
    if p.returncode > 1:
        log.error("%s: e2fsck: %s", device, (p.stdout or p.stderr).strip()[:1000])
        raise Damaged("its file system has errors that are not repaired without a person: ask an operator")


def remove(sid: str) -> None:
    """The share with all that is left of it."""
    umount(sid)
    for name in ("fsp", "fsnew", "fsold", "fs", "fsx"):   # the pool takes what is in it along
        drop(f"{name}-{sid}", have())
    m = MOUNTS / sid
    if m.exists():
        m.rmdir()


def settle(sid: str, disks: dict) -> bool:
    """End a revert that stopped halfway through its renames. True when there was something to end."""
    new, live, old = (f"{x}-{sid}" for x in ("fsnew", "fs", "fsold"))
    if old not in disks:
        return False
    if live not in disks:
        rename(new if new in disks else old, live)
    drop(old, have())
    return True


def create(s: dict) -> None:
    """A new share, empty or with the files of a snapshot."""
    sid, mb = s["id"], s["size_gb"] * GB
    new = f"fsnew-{sid}"
    remove(sid)   # what an earlier try left
    make_pool(sid, mb)
    sh("lvcreate", "-y", "-q", "-kn", "-V", f"{mb}M", "--thinpool", f"{VG}/fsp-{sid}", "-n", new, VG)
    if s["snapshot_id"]:
        # ponytail: a copy, so that the share and the snapshot need nothing of each other afterwards; it reads only blocks in use
        sh("e2image", "-ra", dev(f"fss-{s['snapshot_id']}"), dev(new), timeout=LONG)
        check(dev(new))
        sh("tune2fs", "-U", "random", dev(new))   # ganesha does not export two file systems of one UUID
        sh("resize2fs", dev(new), timeout=LONG)
    else:
        sh("mkfs.ext4", "-q", "-E", "nodiscard", dev(new))
    rename(new, f"fs-{sid}")


def extend(sid: str, size_gb: int, room_mb: int) -> None:
    disks = have()
    disk = disks[f"fs-{sid}"]
    if disk["mb"] < size_gb * GB:
        try:
            if disk["pool"]:
                grow_pool(sid, room_mb, disks)
            sh("lvextend", "-q", "-L", f"{size_gb * GB}M", dev(f"fs-{sid}"))
        except RuntimeError as exc:
            if no_room(exc):
                raise Refused(f"it did not grow to {size_gb} GB: the storage node has no room for it") from None
            raise
    sh("resize2fs", dev(f"fs-{sid}"), timeout=LONG)


def once(what: str):
    """For work that takes the share away from its users: when it fails it is given up, not tried again every few seconds."""
    def wrap(fn):
        def go(sid: str, *args) -> None:
            try:
                fn(sid, *args)
            except (Refused, Damaged):
                raise
            except Exception as exc:
                log.error("share %s: it was not %s: %s", sid, what, exc)
                raise Refused(f"it was not {what}: the storage node could not do it; its log says why") from exc
        return go
    return wrap


def cut(d: str, size_gb: int, cut_disk) -> None:
    """The file system first: the disk is only cut where nothing is."""
    check(d)
    p = run(["resize2fs", d, f"{size_gb}G"], check=False, timeout=LONG)
    if p.returncode:
        text = (p.stderr or p.stdout).strip()
        check(d)
        if "smaller than minimum" in text or "No space left" in text:
            raise Refused(f"it did not shrink to {size_gb} GB: its files do not fit")
        raise RuntimeError(f"resize2fs failed: {text[:300]}")
    try:
        cut_disk()
    except RuntimeError:
        sh("resize2fs", d, timeout=LONG)   # as large as its disk again
        raise


@once("made smaller")
def shrink(sid: str, size_gb: int) -> None:
    """Not mounted."""
    d = dev(f"fs-{sid}")
    cut(d, size_gb, lambda: sh("lvreduce", "-y", "-f", "-q", "-L", f"{size_gb * GB}M", d))


@once("put back to its snapshot")
def revert(sid: str, snap: str, task: str, room_mb: int) -> None:
    """Not mounted. A writable snapshot of the snapshot takes the place of the share, so the snapshot stays as it is."""
    disks, new = have(), f"fsnew-{sid}"
    if f"fss-{snap}" not in disks:
        raise RuntimeError("the snapshot has no disk on the storage node")
    drop(new, disks)
    grow_pool(sid, room_mb, disks)
    sh("lvcreate", "-y", "-q", "-s", "-kn", "-prw", "--addtag", tag(task), "-n", new, f"{VG}/fss-{snap}")
    rename(f"fs-{sid}", f"fsold-{sid}")
    rename(new, f"fs-{sid}")
    drop(f"fsold-{sid}", have())


def snapshot(sid: str, snap: str, room_mb: int) -> None:
    """While the share is in use: the kernel holds its writes until the files on the disk are whole."""
    disks = have()
    disk = disks[f"fs-{sid}"]
    if f"fsp-{sid}" not in disks:   # made before 2.0
        make_pool(sid, room_mb)
        disks = have()
    if not disk["pool"]:
        sh("lvconvert", "-y", "-q", "--type", "thin", "--thinpool", f"{VG}/fsp-{sid}", "--originname", f"fsx-{sid}", f"{VG}/fs-{sid}")
    grow_pool(sid, room_mb, disks)
    sh("lvcreate", "-y", "-q", "-s", "-kn", "-pr", "-n", f"fss-{snap}", f"{VG}/fs-{sid}")
