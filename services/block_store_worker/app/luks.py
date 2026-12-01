"""Format a new volume as LUKS with qemu-img. The passphrase comes from key-manager (shared.key_client) into a 0600 tmpfs file
that qemu-img reads with `--object secret,file=`: it is never in the command line, the logs or a message. libvirt/QEMU of the
compute node unlock the same container when the volume is attached."""
import logging
from pathlib import Path

from shared import key_client
from shared.proc import run

from .drivers import ceph, lvm, nfs

log = logging.getLogger(__name__)

GIB = 1024 ** 3
LUKS_OVERHEAD = 16 * 1024 * 1024  # header of the LUKS container; a block device cannot grow, so the volume gets this much less
QEMU_IMG_TIMEOUT = 300
SECRET_ID = "k"


def create_args(kind: str, target: str, size_bytes: int, secret_file: str) -> list[str]:
    """qemu-img argv that creates `target` as a LUKS container. kind: 'luks' (block device or RBD image) or 'qcow2' (NFS file)."""
    fmt = ["-f", "luks", "-o", f"key-secret={SECRET_ID}"] if kind == "luks" else \
        ["-f", "qcow2", "-o", f"encrypt.format=luks,encrypt.key-secret={SECRET_ID}"]
    return ["qemu-img", "create", "--object", f"secret,id={SECRET_ID},file={secret_file}", *fmt, target, str(size_bytes)]


def _format(kind: str, target: str, size_bytes: int, key_id: str) -> None:
    with key_client.passphrase_file(key_id) as secret_file:
        run(create_args(kind, target, size_bytes, secret_file), timeout=QEMU_IMG_TIMEOUT)


def create_blank(backend: str, lv: str, size_gb: int, key_id: str, lvm_type: str = "default") -> str:
    """A new encrypted volume of `backend`; returns its path. What was made is removed again when formatting fails."""
    if backend == "lvm":
        path = lvm.create(lv, size_gb, lvm_type=lvm_type)
        try:
            _format("luks", path, size_gb * GIB - LUKS_OVERHEAD, key_id)
        except Exception:
            _quietly(lvm.delete, lv)
            raise
        return path
    if backend == "ceph":  # qemu-img makes the RBD image itself (the LUKS header sits inside it), so no `rbd create`
        try:
            _format("luks", ceph.qemu_target(lv), size_gb * GIB, key_id)
        except Exception:
            _quietly(ceph.delete, lv)
            raise
        return f"rbd:{ceph.pool()}/{lv}"
    path = nfs._vol_path(lv)
    try:
        path.unlink(missing_ok=True)
        _format("qcow2", str(path), size_gb * GIB, key_id)
    except Exception:
        _quietly(Path.unlink, path, True)
        raise
    return str(path)


def resize_args(path: str, size_bytes: int, secret_file: str) -> list[str]:
    """qemu-img argv that resizes the qcow2 file of an encrypted NFS volume (it must open the LUKS layer to do it)."""
    image = f"driver=qcow2,encrypt.key-secret={SECRET_ID},file.driver=file,file.filename={path}"
    return ["qemu-img", "resize", "--object", f"secret,id={SECRET_ID},file={secret_file}", "--image-opts", image, str(size_bytes)]


def extend(backend: str, lv: str, new_size_gb: int, key_id: str) -> None:
    """Grow an encrypted volume. An LVM volume and a Ceph image are LUKS containers that run to the end of the device, so
    growing the device is enough (no filesystem step: the container holds the guest's disk, not a filesystem the host can
    see). An NFS volume is a qcow2 whose LUKS layer qemu-img has to unlock."""
    if backend == "lvm":
        lvm.extend(lv, new_size_gb, resize_fs=False)
    elif backend == "ceph":
        ceph.extend(lv, new_size_gb)
    else:
        path = nfs._vol_path(lv)
        with key_client.passphrase_file(key_id) as secret_file:
            run(resize_args(str(path), new_size_gb * GIB, secret_file), timeout=QEMU_IMG_TIMEOUT)


def _quietly(func, *args) -> None:
    try:
        func(*args)
    except Exception as exc:  # the original error is the one that matters
        log.warning("cleanup after a failed format: %s", exc)
