"""Retype that encrypts or decrypts a detached volume.

The volume is copied with qemu-img into a new volume `<name>-rt` (a LUKS container when encrypting, a plain volume when
decrypting) through the LUKS layer on the encrypted side, so the guest's disk is the same bytes afterwards. Then the old
volume is renamed `<name>-old`, the copy takes the usual name (`vol-<id>`: delete, extend and export find it by that name)
and the old one is deleted. A failure before the swap removes the copy; a failed swap puts the old name back. The result
goes to block-store (`/internal/volumes/{id}/retyped`), which keeps the keys: it swaps them, or gives the new one back.
"""
from __future__ import annotations

import json
import logging

import requests

from shared import catalog, key_client
from shared.internal import internal_headers
from shared.proc import run

from . import images, luks
from .drivers import ceph, lvm, nfs

log = logging.getLogger(__name__)

COPY_TIMEOUT = None   # a copy of a large volume can take hours
INFO_TIMEOUT = 120


def _lv_name(volume_id: str) -> str:
    return f"vol-{volume_id.replace('-', '')[:24]}"


def path_of(backend: str, name: str) -> str:
    if backend == "lvm":
        return f"/dev/{lvm.vg_name()}/{name}"
    if backend == "ceph":
        return f"rbd:{ceph.pool()}/{name}"
    return str(nfs._vol_path(name))


def plain_opts(backend: str, name: str, path: str) -> str:
    """qemu-img image options of a plain volume."""
    if backend == "nfs":
        return f"driver=qcow2,file.driver=file,file.filename={path}"
    if backend == "ceph":
        return f"driver=raw,file.driver=rbd,file.filename={ceph.qemu_target(name)}"
    return f"driver=raw,file.driver=host_device,file.filename={path}"


def opts(backend: str, name: str, path: str, encrypted: bool) -> str:
    return luks.target_opts(backend, name, path) if encrypted else plain_opts(backend, name, path)


def _secret(secret_file: str | None) -> list[str]:
    return ["--object", f"secret,id={luks.SECRET_ID},file={secret_file}"] if secret_file else []


def guest_size(source: str, secret_file: str | None) -> int:
    """Bytes the guest sees of the volume opened with `source` (image options)."""
    out = run(["qemu-img", "info", "--output=json", *_secret(secret_file), "--image-opts", source], timeout=INFO_TIMEOUT)
    return int(json.loads(out.stdout)["virtual-size"])


def copy_args(source: str, target: str, secret_file: str | None) -> list[str]:
    return ["qemu-img", "convert", "-n", *_secret(secret_file), "--image-opts", "--target-image-opts", source, target]


def _file_exists(name: str) -> bool:
    return nfs._vol_path(name).exists()


def _rename_file(name: str, new_name: str) -> None:
    nfs._vol_path(name).rename(nfs._vol_path(new_name))


def _exists(backend: str, name: str) -> bool:
    return {"lvm": lvm.exists, "ceph": ceph.exists}.get(backend, _file_exists)(name)


def _rename(backend: str, name: str, new_name: str) -> None:
    {"lvm": lvm.rename, "ceph": ceph.rename}.get(backend, _rename_file)(name, new_name)


def _delete(backend: str, name: str) -> None:
    {"lvm": lvm.delete, "ceph": ceph.delete}.get(backend, nfs.delete)(name)


def _make_plain(backend: str, name: str, size_gb: int, size: int, lvm_type: str) -> str:
    """A plain volume that holds at least `size` bytes."""
    if backend == "lvm":
        path = lvm.create(name, size_gb, lvm_type=lvm_type)
        if lvm.size_bytes(path) < size:
            lvm.grow(name, size)
        return path
    if size > size_gb * luks.GIB:
        raise RuntimeError(f"the volume holds {size} bytes, more than its {size_gb} GB")
    return ceph.create(name, size_gb) if backend == "ceph" else nfs.create(name, size_gb)


def _image_api_url() -> str:
    return catalog.url("image").rstrip("/")


def report(volume_id: str, body: dict) -> None:
    url = f"{catalog.url('volume').rstrip('/')}/internal/volumes/{volume_id}/retyped"
    resp = requests.post(url, json=body, headers=internal_headers(), timeout=30)
    if resp.status_code >= 400:
        log.error("block-store refused the retype report of %s: %s %s", volume_id, resp.status_code, resp.text[:200])


def _quietly(what: str, func, *args) -> None:
    try:
        func(*args)
    except Exception as exc:   # best-effort cleanup; the first error is the one reported
        log.warning("retype: could not %s: %s", what, exc)


def retype(args: dict) -> str:
    """Do the copy and the swap; returns the volume's path. Raises RetypeError (with `intact`) on failure."""
    backend, size_gb = args.get("backend", "lvm"), int(args["size_gb"])
    old_key, new_key = args.get("old_key_id"), args.get("new_key_id")
    name = _lv_name(args["volume_id"])
    tmp, old = f"{name}-rt", f"{name}-old"
    if _exists(backend, old):
        raise RetypeError(f"a volume {old} is left from an earlier retype; check that nothing uses it and remove it first")
    if _exists(backend, tmp):   # a copy left by an attempt that died: only a retype makes this name
        _delete(backend, tmp)
    parent = images.base_parent(name) if backend == "ceph" else None
    source_path = path_of(backend, name)
    with key_client.passphrase_file(old_key or new_key) as secret_file:
        source = opts(backend, name, source_path, bool(old_key))
        size = guest_size(source, secret_file if old_key else None)
        if new_key:
            target_path = luks.create_exact(backend, tmp, size_gb, size, new_key)
        else:
            target_path = _make_plain(backend, tmp, size_gb, size, args.get("lvm_type") or "default")
        try:
            if backend == "ceph" and (args.get("max_iops") or args.get("max_throughput")):
                ceph.set_qos(tmp, max_iops=args.get("max_iops"), max_throughput_mbps=args.get("max_throughput"))
            run(copy_args(source, opts(backend, tmp, target_path, bool(new_key)), secret_file), timeout=COPY_TIMEOUT)
        except Exception:
            _quietly(f"remove {tmp}", _delete, backend, tmp)
            raise
    _rename(backend, name, old)
    try:
        _rename(backend, tmp, name)
    except Exception as exc:
        try:
            _rename(backend, old, name)
        except Exception as back:
            raise RetypeError(f"{exc}; the old volume is now {old} and the copy {tmp}: {back}", intact=False) from back
        _quietly(f"remove {tmp}", _delete, backend, tmp)
        raise
    _quietly(f"remove {old}", _delete, backend, old)
    if parent:
        _quietly(f"release base {parent}", images.release_base, parent, _image_api_url())
    return source_path


class RetypeError(RuntimeError):
    def __init__(self, message: str, intact: bool = True):
        super().__init__(message)
        self.intact = intact


def handle_retype_volume(args: dict) -> None:
    volume_id = args["volume_id"]
    keys = {"new_type": args.get("new_type"), "old_key_id": args.get("old_key_id"), "new_key_id": args.get("new_key_id")}
    log.info("Retype of volume %s (%s): %s", volume_id, args.get("backend"), "encrypting" if args.get("new_key_id") else "decrypting")
    try:
        path = retype(args)
    except Exception as exc:
        log.error("Retype of volume %s failed: %s", volume_id, exc, exc_info=True)
        body = {"ok": False, "error": str(exc), "intact": getattr(exc, "intact", True), **keys}
    else:
        log.info("Retype of volume %s done: %s", volume_id, path)
        body = {"ok": True, "path": path, **keys}
    try:
        report(volume_id, body)
    except Exception as exc:
        log.error("Retype of volume %s: block-store not told (%s); the volume stays `retyping`", volume_id, exc)
