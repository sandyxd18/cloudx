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


def guest_bytes(backend: str, size_gb: int) -> int:
    """What the guest sees of a new encrypted volume of `size_gb` (see create_blank: an LV also holds the LUKS header)."""
    return size_gb * GIB - (LUKS_OVERHEAD if backend == "lvm" else 0)


def target_opts(backend: str, lv: str, path: str) -> str:
    """qemu-img `--target-image-opts` that open the encrypted volume `lv` (at `path`) through its LUKS layer."""
    if backend == "nfs":
        return f"driver=qcow2,encrypt.key-secret={SECRET_ID},file.driver=file,file.filename={path}"
    if backend == "ceph":
        return f"driver=luks,key-secret={SECRET_ID},file.driver=rbd,file.filename={ceph.qemu_target(lv)}"
    return f"driver=luks,key-secret={SECRET_ID},file.driver=host_device,file.filename={path}"


def write_args(source: str, source_format: str, target: str, secret_file: str) -> list[str]:
    """qemu-img argv that writes the image file `source` into an existing encrypted volume (`target`: target_opts)."""
    return ["qemu-img", "convert", "-n", "--object", f"secret,id={SECRET_ID},file={secret_file}", "-f", source_format, source,
            "--target-image-opts", target]


def create_from_image(backend: str, lv: str, size_gb: int, source: str, source_format: str, key_id: str,
                      lvm_type: str = "default") -> str:
    """A new encrypted volume holding the image file `source`; returns its path. The container is formatted first and the
    image written through its LUKS layer. What was made is removed again when writing fails."""
    path = create_blank(backend, lv, size_gb, key_id, lvm_type=lvm_type)
    try:
        with key_client.passphrase_file(key_id) as secret_file:
            run(write_args(source, source_format, target_opts(backend, lv, path), secret_file), timeout=None)
    except Exception:
        _remove(backend, lv, path)
        raise
    return path


def _remove(backend: str, lv: str, path: str) -> None:
    if backend == "lvm":
        _quietly(lvm.delete, lv)
    elif backend == "ceph":
        _quietly(ceph.delete, lv)
    else:
        _quietly(Path.unlink, Path(path), True)


MIN_HEADER = 4040 * 512   # a LUKS1 header with its eight key slots, as qemu-img and cryptsetup write it (512-bit key)
SECTOR = 512


def cryptsetup_args(device: str, header_bytes: int, secret_file: str) -> list[str]:
    """cryptsetup argv that formats `device` as LUKS1 (what QEMU reads) with the guest's data starting at `header_bytes`."""
    return ["cryptsetup", "luksFormat", "--batch-mode", "--type", "luks1", "--cipher", "aes-xts-plain64", "--key-size", "512",
            "--hash", "sha256", "--align-payload", str(header_bytes // SECTOR), "--key-file", secret_file, device]


def create_exact(backend: str, lv: str, size_gb: int, size: int, key_id: str) -> str:
    """A new encrypted volume whose guest sees exactly `size` bytes: what libvirt needs to mirror a disk into it. qemu-img makes
    an RBD image or a file in any size. An LV also holds the header: it is grown when it is too small for both, and the header
    takes up what is left over."""
    if backend == "lvm":
        path = lvm.create(lv, size_gb)
        try:
            if lvm.size_bytes(path) < size + MIN_HEADER:
                lvm.grow(lv, size + MIN_HEADER)
            header = lvm.size_bytes(path) - size
            with key_client.passphrase_file(key_id) as secret_file:
                run(cryptsetup_args(path, header, secret_file), timeout=QEMU_IMG_TIMEOUT)
        except Exception:
            _quietly(lvm.delete, lv)
            raise
        return path
    if backend == "ceph":
        if ceph.exists(lv):   # may be the copy kept after an earlier failure
            raise RuntimeError(f"the Ceph pool already has an image {lv}; check that nothing uses it and remove it first")
        try:
            _format("luks", ceph.qemu_target(lv), size, key_id)
        except Exception:
            _quietly(ceph.delete, lv)
            raise
        return f"rbd:{ceph.pool()}/{lv}"
    path = nfs._vol_path(lv)   # the caller has checked that there is no such file
    try:
        _format("qcow2", str(path), size, key_id)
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
