"""Encrypted images: the LUKS container of an encrypted volume, stored raw by image-api with the image's own copy of the key
(`cinder_encryption_key_id`, as Cinder does on Glance).

An LVM or Ceph volume is a LUKS container already, so its snapshot is uploaded byte for byte and a volume made from the image
gets the same bytes, never decrypted. An NFS volume is a qcow2 with a LUKS layer: qemu-img writes what the guest sees into a
new LUKS container under the same key, and back into a qcow2 for an NFS volume. The volume's key is a copy of the image's,
so the passphrase is the same; it reaches qemu-img only as a 0600 tmpfs file (shared.key_client).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from shared import key_client
from shared.proc import output, run

from . import luks
from .drivers import ceph, lvm

GIB = 1024 ** 3
INFO_TIMEOUT = 120
SECRET = luks.SECRET_ID


def _secret(secret_file: str) -> list[str]:
    return ["--object", f"secret,id={SECRET},file={secret_file}"]


def export_container(snapshot_path: str, backend: str, key_id: str, dest: str, export_raw) -> None:
    """Write the LUKS container of an encrypted snapshot to the file `dest`. `export_raw(path, backend, dest)` copies an
    LVM or Ceph snapshot as it is."""
    if backend != "nfs":
        export_raw(snapshot_path, backend, dest)
        return
    source = f"driver=qcow2,encrypt.key-secret={SECRET},file.driver=file,file.filename={snapshot_path}"
    with key_client.passphrase_file(key_id) as secret_file:
        run(["qemu-img", "convert", *_secret(secret_file), "--image-opts", source, "-O", "luks", "-o", f"key-secret={SECRET}",
             dest], timeout=None)


def _container(path: str) -> dict:
    info = json.loads(output(["qemu-img", "info", "--output=json", path], timeout=INFO_TIMEOUT))
    if info.get("format") != "luks":
        raise RuntimeError(f"the image is encrypted but its file is not a LUKS container ('{info.get('format')}')")
    return info


def make_volume(lv: str, backend: str, size_gb: int, source: str, key_id: str, lvm_type: str = "default") -> str:
    """A new encrypted volume holding the LUKS container in the file `source`; returns its path. `key_id` is the volume's own
    copy of the image's key. The guest sees the container's disk; a bigger volume leaves the rest of the device for later
    growth, as an extended volume does. What was made is removed again when the copy fails."""
    guest = int(_container(source)["virtual-size"])
    if guest > size_gb * GIB:
        raise RuntimeError(f"the volume ({size_gb} GB) is smaller than the image ({guest / GIB:.1f} GB)")
    if backend == "lvm":
        path = lvm.create(lv, size_gb, lvm_type=lvm_type)
        try:
            lvm.fit(lv, source)   # a container from NFS holds its header on top of the guest's disk
            run(["qemu-img", "convert", "-n", "-f", "raw", "-O", "raw", source, path], timeout=None)
        except Exception:
            luks._remove("lvm", lv, path)
            raise
        return path
    if backend == "ceph":
        keep = os.path.getsize(source) >= size_gb * GIB   # never shrink the container: its end is the guest's disk
        try:
            return ceph.create_from_source(lv, source, size_gb, keep_size=keep, source_raw=True)
        except Exception:
            luks._remove("ceph", lv, "")
            raise
    path = luks.create_blank("nfs", lv, size_gb, key_id)
    try:
        with key_client.passphrase_file(key_id) as secret_file:
            run(["qemu-img", "convert", "-n", *_secret(secret_file), "--image-opts",
                 f"driver=luks,key-secret={SECRET},file.driver=file,file.filename={source}",
                 "--target-image-opts", luks.target_opts("nfs", lv, path)], timeout=None)
    except Exception:
        Path(path).unlink(missing_ok=True)
        raise
    return path
