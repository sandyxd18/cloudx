"""
NFS volume driver for cloudx block storage.

Requires:
  - STORAGE_NFS_DRIVER=true in env
  - STORAGE_NFS_DIR: local mount path of the NFS share (default: /var/lib/cloudx/volumes)
  - qemu-img available on host

Volumes are stored as qcow2 files in {STORAGE_NFS_DIR}/{volume_name}.qcow2.
Both storage node and compute nodes mount the same NFS export at {STORAGE_NFS_DIR},
allowing compute hypervisors (libvirt) to attach disks directly via shared filesystem.
"""

import json
import logging
import os
import shutil
from pathlib import Path

from shared.proc import run

log = logging.getLogger(__name__)

STORAGE_NFS_DIR = os.getenv("STORAGE_NFS_DIR", "/var/lib/cloudx/volumes")
QEMU_IMG_TIMEOUT = 120  # create / resize; whole-image copies are unlimited


def _ensure_dir() -> Path:
    p = Path(STORAGE_NFS_DIR)
    p.mkdir(parents=True, exist_ok=True)
    return p


def _vol_path(name: str) -> Path:
    return _ensure_dir() / f"{name}.qcow2"


def exists(volume_name: str) -> bool:
    return _vol_path(volume_name).exists()


def create(volume_name: str, size_gb: int, **kwargs) -> str:
    """Create a new qcow2 volume file in the NFS directory."""
    path = _vol_path(volume_name)
    if path.exists():
        log.warning("NFS: volume file %s already exists, overwriting", path)
        path.unlink()

    cmd = ["qemu-img", "create", "-f", "qcow2", str(path), f"{size_gb}G"]
    run(cmd, timeout=QEMU_IMG_TIMEOUT)

    log.info("NFS: created volume %s at %s (%dGB)", volume_name, path, size_gb)
    return str(path)


def create_from_source(volume_name: str, source_path: str, size_gb: int) -> str:
    """Convert source image to qcow2 and resize to size_gb."""
    path = _vol_path(volume_name)
    if path.exists():
        path.unlink()

    cmd = ["qemu-img", "convert", "-O", "qcow2", source_path, str(path)]
    run(cmd, timeout=None)  # copies the whole image

    # Resize to requested volume size
    res_resize = run(["qemu-img", "resize", str(path), f"{size_gb}G"], check=False, timeout=QEMU_IMG_TIMEOUT)
    if res_resize.returncode != 0:
        log.warning("qemu-img resize warning: %s", res_resize.stderr)

    log.info("NFS: created volume %s from %s at %s (%dGB)", volume_name, source_path, path, size_gb)
    return str(path)


def delete(volume_name: str) -> None:
    """Delete a volume file."""
    path = _vol_path(volume_name)
    if path.exists():
        path.unlink()
        log.info("NFS: deleted volume %s (%s)", volume_name, path)
    else:
        log.warning("NFS: delete requested for non-existent volume %s", path)


def size_bytes(volume_name: str) -> int:
    """How large the disk in the file is."""
    return int(json.loads(run(["qemu-img", "info", "-f", "qcow2", "--output=json", str(_vol_path(volume_name))], timeout=QEMU_IMG_TIMEOUT).stdout)["virtual-size"])


def extend(volume_name: str, new_size_gb: int) -> None:
    """Resize volume file to new_size_gb."""
    path = _vol_path(volume_name)
    if not path.exists():
        raise RuntimeError(f"volume file not found: {path}")

    cmd = ["qemu-img", "resize", str(path), f"{new_size_gb}G"]
    run(cmd, timeout=QEMU_IMG_TIMEOUT)

    log.info("NFS: extended volume %s to %dGB", volume_name, new_size_gb)


def snapshot_path(snap_name: str) -> str:
    return str(_vol_path(snap_name))


def snapshot(volume_name: str, snap_name: str, cow_gb: int = 1) -> str:
    """Copy the file of a volume no running guest writes to. The snapshot stands on its own: an overlay on the volume's file would
    change with every later write to the volume.

    The file is copied byte for byte (`-f raw`), which keeps an encrypted volume encrypted without its key, and by qemu-img,
    which takes qemu's lock on the file: it fails if a guest has it open, where `cp` would copy a file that is changing."""
    src_path = _vol_path(volume_name)
    if not src_path.exists():
        raise RuntimeError(f"volume file not found: {src_path}")

    snap_path = _vol_path(snap_name)
    snap_path.unlink(missing_ok=True)
    try:
        run(["qemu-img", "convert", "-f", "raw", "-O", "raw", str(src_path), str(snap_path)], timeout=None)
    except Exception:
        snap_path.unlink(missing_ok=True)
        raise
    log.info("NFS: created snapshot %s at %s", snap_name, snap_path)
    return str(snap_path)


def clone(source_path: str, snap_name: str, new_volume: str, encrypted: bool = False) -> str:
    """Clone an existing image/snapshot to a new volume file. An encrypted source is copied byte for byte (qemu-img convert would
    need its key and write a plain copy)."""
    dst_path = _vol_path(new_volume)
    if dst_path.exists():
        dst_path.unlink()
    if encrypted:
        shutil.copy2(source_path, dst_path)
        return str(dst_path)

    cmd = ["qemu-img", "convert", "-O", "qcow2", source_path, str(dst_path)]
    run(cmd, timeout=None)  # copies the whole image

    log.info("NFS: cloned %s to %s", source_path, dst_path)
    return str(dst_path)


def restore(volume_name: str, backup_file: str, encrypted: bool = False) -> str:
    """Make a volume from its backup, a qcow2 file. A file that takes data from another one is not a backup CloudX made, and
    qemu-img would read that other file. An encrypted backup is copied as it is: qemu-img convert would need its key (and
    `qemu-img info` reads the header without it)."""
    info = json.loads(run(["qemu-img", "info", "-f", "qcow2", "--output=json", backup_file], timeout=QEMU_IMG_TIMEOUT).stdout)
    if info.get("backing-filename") or info.get("format-specific", {}).get("data", {}).get("data-file"):
        raise RuntimeError("the backup takes its data from another file")
    path = _vol_path(volume_name)
    path.unlink(missing_ok=True)
    if encrypted:
        if not info.get("encrypted"):
            raise RuntimeError("the backup of an encrypted volume is not encrypted")
        try:
            shutil.copyfile(backup_file, path)
        except Exception:
            path.unlink(missing_ok=True)
            raise
    else:
        run(["qemu-img", "convert", "-f", "qcow2", "-O", "qcow2", backup_file, str(path)], timeout=None)
    log.info("NFS: restored volume %s at %s", volume_name, path)
    return str(path)
