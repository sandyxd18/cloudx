"""Cold copy of a detached volume to another backend (LVM, Ceph, NFS). One qemu-img reads the old volume and writes the new
one directly: nothing goes through a file on this node's disk. An encrypted volume is opened through its LUKS layer on both
sides with the same key, so a LUKS container (an LV, an RBD image) becomes an encrypted qcow2 (an NFS file) and back, and the
guest sees the same bytes. The copy asks `cancelled()` every POLL_SECONDS and stops when it says so. A copy that fails or is
cancelled leaves no new volume behind; the old one is never touched here."""
import json
import logging
import math
from collections.abc import Callable

from shared import key_client
from shared.proc import run, run_cancellable

from . import luks
from .drivers import ceph, lvm, nfs

log = logging.getLogger(__name__)

GIB = 1024 ** 3
POLL_SECONDS = 5
INFO_TIMEOUT = 120


def _rbd_name(path: str) -> str:
    return path.split(":", 1)[-1].split("/", 1)[-1]


def _plain_source(backend: str, path: str) -> tuple[str, str]:
    """(format, location) qemu-img reads an unencrypted volume from."""
    if backend == "ceph":
        return "raw", ceph.qemu_target(_rbd_name(path))
    return ("qcow2" if backend == "nfs" else "raw"), path


def _virtual_size(cmd: list[str]) -> int:
    return int(json.loads(run(cmd, timeout=INFO_TIMEOUT).stdout)["virtual-size"])


def _refuse_existing(target: str, lv: str) -> None:
    """The new volume takes the standard name; one that is there already may be a copy kept after an earlier failure."""
    if target == "lvm" and lvm.exists(lv):
        raise RuntimeError(f"this node already has an LV {lv}; check that nothing uses it and remove it first")
    if target == "ceph" and ceph.exists(lv):
        raise RuntimeError(f"the Ceph pool already has an image {lv}; check that nothing uses it and remove it first")
    if target == "nfs" and nfs.exists(lv):
        raise RuntimeError(f"the NFS share already has a file {lv}.qcow2; check that nothing uses it and remove it first")


def _make_plain(target: str, lv: str, size_gb: int, size: int) -> tuple[str, str, str]:
    """A new, empty unencrypted volume that holds `size` bytes: (its path, the format and location qemu-img writes)."""
    gb = max(size_gb, math.ceil(size / GIB))
    if target == "lvm":
        path = lvm.create(lv, size_gb)
        lvm.grow(lv, size)   # nothing to do unless the old volume is bigger than size_gb
        return path, "raw", path
    if target == "ceph":
        ceph.create(lv, gb)
        return f"rbd:{ceph.pool()}/{lv}", "raw", ceph.qemu_target(lv)
    path = nfs.create(lv, gb)
    return path, "qcow2", path


def _remove(target: str, lv: str) -> None:
    try:
        {"lvm": lvm.delete, "ceph": ceph.delete, "nfs": nfs.delete}[target](lv)
    except Exception as exc:  # the copy's own error is the one that matters
        log.warning("could not remove the half-made %s volume %s: %s", target, lv, exc)


def copy(source: str, path: str, target: str, lv: str, size_gb: int, key_id: str | None,
         cancelled: Callable[[], bool], timeout: float | None) -> str:
    """Copy the volume at `path` (backend `source`) to a new volume `lv` on `target`; returns the new path. Raises
    shared.proc.Cancelled when `cancelled()` said so during the copy, and the error of anything else that failed."""
    _refuse_existing(target, lv)
    made = False
    try:
        if key_id:
            with key_client.passphrase_file(key_id) as secret_file:
                secret = ["--object", f"secret,id={luks.SECRET_ID},file={secret_file}"]
                src = luks.target_opts(source, _rbd_name(path) if source == "ceph" else lv, path)
                size = _virtual_size(["qemu-img", "info", *secret, "--image-opts", src, "--output=json"])
                new_path = luks.create_exact(target, lv, size_gb, size, key_id)   # removes what it made when it fails
                made = True
                # no --target-is-zero: the fresh container's unwritten blocks do not decrypt to zeros
                argv = ["qemu-img", "convert", "-n", *secret, "--image-opts", src,
                        "--target-image-opts", luks.target_opts(target, lv, new_path)]
                run_cancellable(argv, cancelled=cancelled, every=POLL_SECONDS, timeout=timeout)
            return new_path
        fmt, location = _plain_source(source, path)
        size = _virtual_size(["qemu-img", "info", "-f", fmt, "--output=json", location])
        made = True
        new_path, out_fmt, out = _make_plain(target, lv, size_gb, size)
        # a new LV is zeroed, a new RBD image and qcow2 read as zeros: only the data is written
        argv = ["qemu-img", "convert", "-n", "--target-is-zero", "-f", fmt, "-O", out_fmt, location, out]
        run_cancellable(argv, cancelled=cancelled, every=POLL_SECONDS, timeout=timeout)
        return new_path
    except BaseException:
        if made:
            _remove(target, lv)
        raise
