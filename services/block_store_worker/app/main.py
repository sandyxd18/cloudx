from __future__ import annotations
from shared.config import load_service_config
load_service_config("block-store-worker")
"""
cloudx block-store-worker — AMQP Consumer (Block Store Volume Worker)
=====================================================================

Consumes messages from RabbitMQ queue ``block-store``.
Executes actual LVM / Ceph RBD storage operations.
Reports results back to Conductor (DB updates) and publishes events.

Handlers:
  create_volume    — allocate block storage, update DB via conductor
  delete_volume    — remove block storage, delete DB record via conductor
  extend_volume    — resize block storage, update size in DB via conductor
  create_snapshot  — LVM snapshot / Ceph snapshot, update DB via conductor
  delete_snapshot  — remove snapshot, delete DB record via conductor
"""


import logging
import os
import shutil
import socket
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Callable
from urllib.parse import quote

import requests

# Append parent so shared/ is importable
from shared import catalog, disk_image  # noqa: E402
from shared.internal import internal_headers  # noqa: E402
from shared.proc import run  # noqa: E402
from shared import iscsi_initiator  # noqa: E402
from shared.rpc import RPCClient, RPCConsumer, host_queue  # noqa: E402

from .drivers import lvm, ceph, nfs, nfs_fence, iscsi  # noqa: E402

# ── Config ────────────────────────────────────────────────────────────────────

RABBITMQ_URL  = os.getenv("RABBITMQ_URL",  "amqp://cloudx:cloudx@127.0.0.1:5672/")
LOG_LEVEL     = os.getenv("LOG_LEVEL", "INFO")

STORAGE_LVM_DRIVER      = os.getenv("STORAGE_LVM_DRIVER", "false").lower() == "true"
STORAGE_CEPH_RBD_DRIVER = os.getenv("STORAGE_CEPH_RBD_DRIVER", "false").lower() == "true"
STORAGE_NFS_DRIVER      = os.getenv("STORAGE_NFS_DRIVER", "true").lower() == "true"
STORAGE_NFS_FENCE       = os.getenv("STORAGE_NFS_FENCE", "false").lower() == "true"  # this worker runs on the NFS server and may cut nodes off it
LVM_VG_NAME  = os.getenv("LVM_VG_NAME", "")
LVM_PV_NAME  = os.getenv("LVM_PV_NAME", "")
CEPH_POOL    = os.getenv("CEPH_POOL", "")
CEPH_CONF    = os.getenv("CEPH_CONF", "/etc/ceph/ceph.conf")

# Name of this storage node. The API addresses volumes to it (volume.host, BLOCK_STORE_LVM_HOSTS).
BLOCK_STORE_HOST = os.getenv("BLOCK_STORE_HOST") or socket.gethostname()
# Export LVM volumes over iSCSI so VMs on other nodes can attach them (needs targetcli-fb, see drivers/iscsi.py)
ISCSI_EXPORT = os.getenv("ISCSI_EXPORT", "false").lower() == "true"

_worker_cfg = load_service_config("block-store-worker")
INTERNAL_TOKEN = os.getenv("INTERNAL_TOKEN", "") or _worker_cfg.get("internal_token", "")
REPLICATION_PORT = int(os.getenv("REPLICATION_PORT", "") or _worker_cfg.get("replication_port", 9870))
REPLICATION_PEERS = os.getenv("REPLICATION_PEERS", "") or _worker_cfg.get("replication_peers", "")

from . import luks, replication

MINIO_ENDPOINT   = os.getenv("MINIO_ENDPOINT", "http://127.0.0.1:9000").rstrip("/")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin")
BACKUP_BUCKET    = os.getenv("BACKUP_BUCKET", "cloudx-backups")

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(name)s] %(levelname)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("block-store-worker")

_rpc = RPCClient(RABBITMQ_URL)


# ═══════════════════════════════════════════════════════════════════════════════
# Conductor helpers
# ═══════════════════════════════════════════════════════════════════════════════

def conductor_update_volume(volume_id: str, fields: dict) -> None:
    try:
        _rpc.cast("conductor", "update_volume", {"volume_id": volume_id, "fields": fields})
    except Exception:  # best-effort: conductor update failure ignored
        pass


def conductor_update_snapshot(snapshot_id: str, fields: dict) -> None:
    _rpc.cast("conductor", "update_snapshot", {"snapshot_id": snapshot_id, "fields": fields})


def conductor_delete_volume(volume_id: str) -> None:
    _rpc.cast("conductor", "delete_volume_record", {"volume_id": volume_id})


def conductor_delete_snapshot(snapshot_id: str) -> None:
    _rpc.cast("conductor", "delete_snapshot_record", {"snapshot_id": snapshot_id})


def conductor_mark_volume_error(volume_id: str, error: str) -> None:
    _rpc.cast("conductor", "mark_volume_error", {"volume_id": volume_id, "error_message": error})


def conductor_mark_snapshot_error(snapshot_id: str, error: str) -> None:
    _rpc.cast("conductor", "mark_snapshot_error", {"snapshot_id": snapshot_id, "error_message": error})


def conductor_update_backup(backup_id: str, fields: dict) -> None:
    _rpc.cast("conductor", "update_backup", {"backup_id": backup_id, "fields": fields})


def conductor_delete_backup(backup_id: str) -> None:
    _rpc.cast("conductor", "delete_backup_record", {"backup_id": backup_id})


def conductor_mark_backup_error(backup_id: str, error: str) -> None:
    _rpc.cast("conductor", "mark_backup_error", {"backup_id": backup_id, "error_message": error})


# ═══════════════════════════════════════════════════════════════════════════════
# LV name helpers (mirror what API uses)
# ═══════════════════════════════════════════════════════════════════════════════

def _lv_name(volume_id: str) -> str:
    return f"vol-{volume_id.replace('-', '')[:24]}"


def _snap_lv_name(snapshot_id: str) -> str:
    return f"snap-{snapshot_id.replace('-', '')[:22]}"


# ═══════════════════════════════════════════════════════════════════════════════
# Image download helper
# ═══════════════════════════════════════════════════════════════════════════════

def _image_api_url(args: dict) -> str:
    """The worker's own IMAGE_API_URL, else the catalog, else the address in the message (the API sends its own, often
    loopback, address: wrong on a storage node), else the old default. A catalog failure only skips to the next."""
    try:
        return catalog.url("image").rstrip("/")
    except catalog.CatalogError as exc:
        log.info("IMAGE_API_URL: %s; using the address in the message or the default", exc)
    return (args.get("_image_api_url") or "http://image-api:8000").rstrip("/")


def download_image(image_ref: str, image_api_url: str) -> tuple[str, dict]:
    """Download an image to a tmp file. Returns (tmp_path, image_dict). An image that takes data from another file is refused:
    converting it would copy that file (any file of this node) into the volume."""
    resp = requests.get(f"{image_api_url}/images/{image_ref}", headers=internal_headers(), timeout=15)
    resp.raise_for_status()
    image = resp.json()
    tmp = tempfile.NamedTemporaryFile(prefix=".img-", delete=False)
    try:
        with requests.get(f"{image_api_url}/images/{image['id']}/download",
                          headers=internal_headers(), timeout=300, stream=True) as dl:
            dl.raise_for_status()
            for chunk in dl.iter_content(chunk_size=4 * 1024 * 1024):
                if chunk:
                    tmp.write(chunk)
        tmp.close()
        disk_image.check(tmp.name)
    except BaseException:
        tmp.close()
        Path(tmp.name).unlink(missing_ok=True)
        raise
    return tmp.name, image


# ═══════════════════════════════════════════════════════════════════════════════
# Backend operations
# ═══════════════════════════════════════════════════════════════════════════════

def _create_backend(volume_id: str, backend: str, size_gb: int,
                    image_ref: str | None, snapshot_id: str | None,
                    source_volume_id: str | None,
                    image_api_url: str) -> str:
    """Create block storage and return its device path."""
    lv = _lv_name(volume_id)

    if image_ref:
        tmp_path, _ = download_image(image_ref, image_api_url)
        try:
            if backend == "lvm":
                return lvm.create_from_source(lv, tmp_path, size_gb)
            else:
                return ceph.create_from_source(lv, tmp_path, size_gb)
        finally:
            try:
                os.unlink(tmp_path)
            except OSError as exc:
                log.warning("could not remove temp file %s: %s", tmp_path, exc)

    if snapshot_id:
        # For LVM: restore from snapshot device path stored in DB
        # For Ceph: clone from snapshot
        # We need the snapshot path — it's passed as "snapshot_path" in the message
        snap_path = snapshot_id  # caller passes snapshot_path separately
        if backend == "lvm":
            dev = lvm.create(lv, size_gb)
            run(["dd", f"if={snap_path}", f"of={dev}", "bs=4M", "status=none"], timeout=None)
            return dev
        else:
            snap_img, _, snap_name = snap_path.partition("@")
            snap_img = snap_img.replace("rbd:", "").split("/", 1)[-1]
            return ceph.clone(snap_img, snap_name, lv)

    if source_volume_id:
        # source_path passed in message
        if backend == "lvm":
            # passed as "source_path" in message
            dev = lvm.create(lv, size_gb)
            return dev  # caller fills in source_path dd
        else:
            return ceph.create(lv, size_gb)

    # Blank volume
    if backend == "lvm":
        return lvm.create(lv, size_gb)
    else:
        return ceph.create(lv, size_gb)


# ═══════════════════════════════════════════════════════════════════════════════
# Handlers
# ═══════════════════════════════════════════════════════════════════════════════

def _fill_out(backend: str, lv: str, size_gb: int, key_id: str | None) -> None:
    """Give a copy the size that was asked for. On Ceph and NFS it comes out as large as its source."""
    if backend == "lvm":
        return
    driver = ceph if backend == "ceph" else nfs
    if driver.size_bytes(lv) >= size_gb * 2 ** 30:
        return
    if key_id:
        luks.extend(backend, lv, size_gb, key_id)
    else:
        driver.extend(lv, size_gb)


def _deleted_meanwhile(volume_id: str) -> bool:
    """Whether block-store says that the volume was deleted while it was being made. Not when it only cannot be asked."""
    try:
        r = requests.get(f"{catalog.url('volume').rstrip('/')}/internal/volumes/{volume_id}", headers=internal_headers(), timeout=10)
        if r.status_code == 404:
            return r.json().get("detail") == f"volume '{volume_id}' not found"   # not the 404 of a proxy or a wrong address
        return r.status_code == 200 and r.json().get("status") == "deleting"
    except Exception as exc:
        log.warning("Cannot ask whether volume %s is still wanted: %s", volume_id, exc)
        return False


def handle_create_volume(args: dict) -> None:
    volume_id      = args["volume_id"]
    backend        = args.get("backend", "lvm")
    size_gb        = int(args["size_gb"])
    image_ref      = args.get("image_ref")
    snapshot_id    = args.get("snapshot_id")
    snapshot_path  = args.get("snapshot_path")     # device path of snapshot
    source_volume_id = args.get("source_volume_id")
    source_path    = args.get("source_path")        # device path of source volume
    image_api_url  = _image_api_url(args) if image_ref else ""
    lvm_type       = args.get("lvm_type", "default")  # default | thin
    max_iops       = args.get("max_iops")           # QoS: from volume type
    max_throughput = args.get("max_throughput")     # QoS: from volume type (MB/s)

    key_id         = args.get("encryption_key_id")  # id of the key-manager secret; the passphrase itself never travels here
    nfs_copy       = {"encrypted": True} if key_id else {}

    log.info("Creating volume %s (%s, %dGB%s)", volume_id, backend, size_gb, ", encrypted" if key_id else "")
    lv = _lv_name(volume_id)

    try:
        if key_id and image_ref:
            raise RuntimeError("an encrypted volume cannot be created from an image")
        if image_ref:
            tmp_path, _ = download_image(image_ref, image_api_url)
            try:
                if backend == "lvm":
                    path = lvm.create_from_source(lv, tmp_path, size_gb)
                elif backend == "ceph":
                    path = ceph.create_from_source(lv, tmp_path, size_gb)
                else:
                    path = nfs.create_from_source(lv, tmp_path, size_gb)
            finally:
                try:
                    os.unlink(tmp_path)
                except OSError as exc:
                    log.warning("could not remove temp file %s: %s", tmp_path, exc)

        elif snapshot_id and snapshot_path:
            snap_lv = _snap_lv_name(snapshot_id)
            if backend == "lvm":
                dev = lvm.create(lv, size_gb)
                if key_id:
                    lvm.fit(lv, snapshot_path)
                run(["dd", f"if={snapshot_path}", f"of={dev}", "bs=4M", "status=none"], timeout=None)
                path = dev
            elif backend == "ceph":
                snap_img, _, snap_name = snapshot_path.partition("@")
                snap_img = snap_img.replace("rbd:", "").split("/", 1)[-1]
                path = ceph.clone(snap_img, snap_name, lv)
            else:
                path = nfs.clone(snapshot_path, snap_lv, lv, **nfs_copy)
            _fill_out(backend, lv, size_gb, key_id)

        elif source_volume_id and source_path:
            if backend == "lvm":
                dev = lvm.create(lv, size_gb)
                if key_id:
                    lvm.fit(lv, source_path)
                run(["dd", f"if={source_path}", f"of={dev}", "bs=4M", "status=none"], timeout=None)
                path = dev
            elif backend == "ceph":
                src_img = source_path.replace("rbd:", "").split("/", 1)[-1]
                path = ceph.copy(src_img, lv)
            else:
                path = nfs.clone(source_path, "", lv, **nfs_copy)
            _fill_out(backend, lv, size_gb, key_id)

        elif snapshot_id or source_volume_id:
            # never fall through to a blank volume: the user asked for a copy
            raise RuntimeError("clone requested but the source path is missing; refusing to create a blank volume")

        elif key_id:
            path = luks.create_blank(backend, lv, size_gb, key_id, lvm_type=lvm_type)

        else:
            # Blank volume
            if backend == "lvm":
                path = lvm.create(lv, size_gb, lvm_type=lvm_type)
            elif backend == "ceph":
                path = ceph.create(lv, size_gb)
            else:
                path = nfs.create(lv, size_gb)

        # ── Apply Ceph QoS if volume type specifies limits ─────────────────
        if backend == "ceph" and (max_iops or max_throughput):
            try:
                ceph.set_qos(lv, max_iops=max_iops, max_throughput_mbps=max_throughput)
            except Exception as qos_exc:
                log.warning("Ceph QoS apply failed for volume %s: %s (volume is still usable)", volume_id, qos_exc)

        if _deleted_meanwhile(volume_id):
            return handle_delete_volume(args)   # that delete came before there was anything to remove
        conductor_update_volume(volume_id, {
            "status": "available",
            "path": path,
            "error_message": None,
        })
        log.info("Volume %s created at %s", volume_id, path)

    except Exception as exc:
        log.error("Failed to create volume %s: %s", volume_id, exc, exc_info=True)
        conductor_mark_volume_error(volume_id, str(exc))


def handle_delete_volume(args: dict) -> None:

    volume_id = args["volume_id"]
    backend   = args.get("backend", "lvm")
    lv        = _lv_name(volume_id)

    log.info("Deleting volume %s (%s)", volume_id, backend)
    try:
        if backend == "lvm":
            if ISCSI_EXPORT:
                iscsi.remove(lv)  # an exported LV is busy until its target is gone
            lvm.delete(lv)
        elif backend == "ceph":
            ceph.delete(lv)
        else:
            nfs.delete(lv)
    except Exception as exc:
        log.warning("Backend delete for volume %s: %s (continuing with DB cleanup)", volume_id, exc)

    # Always delete the DB record regardless of backend result
    conductor_delete_volume(volume_id)
    log.info("Volume %s deleted", volume_id)


def handle_extend_volume(args: dict) -> None:
    volume_id   = args["volume_id"]
    backend     = args.get("backend", "lvm")
    new_size_gb = int(args["new_size_gb"])
    lv          = _lv_name(volume_id)
    key_id      = args.get("encryption_key_id")  # an encrypted volume: grow the LUKS container, never a filesystem

    log.info("Extending volume %s to %dGB (%s%s)", volume_id, new_size_gb, backend, ", encrypted" if key_id else "")
    try:
        if key_id:
            luks.extend(backend, lv, new_size_gb, key_id)
        elif backend == "lvm":
            lvm.extend(lv, new_size_gb)
        elif backend == "ceph":
            ceph.extend(lv, new_size_gb)
        else:
            nfs.extend(lv, new_size_gb)
        conductor_update_volume(volume_id, {
            "status": "available",
            "size_gb": new_size_gb,
            "error_message": None,
        })
        log.info("Volume %s extended to %dGB", volume_id, new_size_gb)
    except Exception as exc:
        log.error("Failed to extend volume %s: %s", volume_id, exc, exc_info=True)
        if args.get("old_size_gb"):   # the new size is on record since it was asked for
            conductor_update_volume(volume_id, {"size_gb": int(args["old_size_gb"])})
        conductor_mark_volume_error(volume_id, str(exc))


def handle_revert_volume(args: dict) -> None:
    volume_id = args["volume_id"]
    log.info("Reverting volume %s from %s", volume_id, args["snapshot_path"])
    try:
        run(["dd", f"if={args['snapshot_path']}", f"of={args['volume_path']}", "bs=4M", "conv=fsync", "status=none"], timeout=None)
        conductor_update_volume(volume_id, {"status": "available", "error_message": None})
    except Exception as exc:
        log.error("Failed to revert volume %s: %s", volume_id, exc, exc_info=True)
        conductor_mark_volume_error(volume_id, str(exc))


NFS_BACKUP_POLL = 5            # seconds between two questions to the compute worker
NFS_BACKUP_TIMEOUT = 7 * 3600  # a little more than the compute worker allows the copy
NFS_BACKUP_SILENCE = 300       # seconds the compute worker may leave the questions unanswered (a restart)


def _nfs_snapshot(lv: str, snap_lv: str, cow_gb: int, server: dict | None) -> str:
    """Snapshot an NFS volume. The file of a running guest's disk keeps changing, so the compute worker of its node has libvirt
    copy the disk as it was at one moment; a file that no guest uses is copied here."""
    if not server:
        return nfs.snapshot(lv, snap_lv, cow_gb)
    queue, path = host_queue("compute", server.get("host")), nfs.snapshot_path(snap_lv)
    args = {"libvirt_domain_name": server["libvirt_domain_name"], "target_dev": server.get("target_dev"),
            "volume_id": server.get("volume_id"), "path": path}
    reply = _rpc.call(queue, "start_disk_backup", args, timeout=60)
    if reply.get("state") == "not-running":
        return nfs.snapshot(lv, snap_lv, cow_gb)
    deadline, answered = time.monotonic() + NFS_BACKUP_TIMEOUT, time.monotonic()
    while True:
        if reply.get("state") == "done":
            return path
        if reply.get("state") != "running":
            raise RuntimeError(f"the compute node could not copy the disk: {reply.get('reason') or reply.get('state')}")
        if time.monotonic() > deadline:
            raise RuntimeError("the compute node did not finish the copy of the disk in time")
        time.sleep(NFS_BACKUP_POLL)
        try:
            reply = _rpc.call(queue, "disk_backup_status", args, timeout=60)
            answered = time.monotonic()
        except Exception as exc:
            if time.monotonic() - answered > NFS_BACKUP_SILENCE:
                raise
            log.warning("no answer about the copy of %s: %s", lv, exc)


def handle_create_snapshot(args: dict) -> None:
    snapshot_id = args["snapshot_id"]
    volume_path = args.get("volume_path", "")
    backend     = args.get("backend", "lvm")
    cow_gb      = int(args.get("cow_gb", 1))
    snap_lv     = _snap_lv_name(snapshot_id)
    # volume_path contains the device path → derive the lv name
    lv = volume_path.split("/")[-1] if volume_path else args.get("name", snap_lv)
    if backend == "nfs":  # the path of an NFS volume is the file; the driver adds the .qcow2 itself
        lv = lv.removesuffix(".qcow2")

    log.info("Creating snapshot %s from %s (%s)", snapshot_id, lv, backend)
    try:
        if backend == "lvm":
            path = lvm.snapshot(lv, snap_lv, cow_gb)
        elif backend == "ceph":
            path = ceph.snapshot(lv, snap_lv, cow_gb)
        else:
            path = _nfs_snapshot(lv, snap_lv, cow_gb, args.get("server"))

        conductor_update_snapshot(snapshot_id, {
            "status": "available",
            "path": path,
        })
        log.info("Snapshot %s created at %s", snapshot_id, path)
        if args.get("_upload_image"):  # a server snapshot: the volume snapshot is only the frozen source of the image
            _upload_snapshot_as_image(path, backend, args["_upload_image"], args)
            handle_delete_snapshot({"snapshot_id": snapshot_id, "backend": backend, "path": path})
    except Exception as exc:
        log.error("Failed to create snapshot %s: %s", snapshot_id, exc, exc_info=True)
        conductor_mark_snapshot_error(snapshot_id, str(exc))


def _upload_snapshot_as_image(snapshot_path: str, backend: str, image: dict, args: dict) -> None:
    """Export a snapshot, convert it to qcow2 and upload it to image-api as an image of `image["project_id"]`."""
    raw = qcow = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".raw", delete=False) as f:
            raw = f.name
        with tempfile.NamedTemporaryFile(suffix=".qcow2", delete=False) as f:
            qcow = f.name
        if backend == "nfs":   # a qcow2 file already
            run(["qemu-img", "convert", "-f", "qcow2", "-O", "qcow2", snapshot_path, qcow], timeout=7200)
        else:
            _export_volume_to_file(snapshot_path, backend, raw)
            run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", raw, qcow], timeout=7200)
        form = {"name": image["name"], "disk_format": "qcow2", "container_format": "bare",
                "visibility": image.get("visibility", "private"), "project_id": image["project_id"]}
        with open(qcow, "rb") as fh:
            resp = requests.post(f"{_image_api_url(args)}/images", headers=internal_headers(), data=form,
                                 files={"file": (f"{image['name']}.qcow2", fh)}, timeout=7200)
        if resp.status_code >= 400:
            raise RuntimeError(f"image upload failed: image-api answered {resp.status_code}: {resp.text[:200]}")
        log.info("Uploaded snapshot %s as image %s", snapshot_path, image["name"])
    finally:
        for tmp in (raw, qcow):
            if tmp:
                Path(tmp).unlink(missing_ok=True)


def handle_delete_snapshot(args: dict) -> None:
    snapshot_id = args["snapshot_id"]
    backend     = args.get("backend", "lvm")
    snap_lv     = _snap_lv_name(snapshot_id)
    if backend in ("lvm", "nfs") and args.get("path"):
        # the stored path names the object; a consistency group snapshot named its members after the group and volume ids
        snap_lv = args["path"].rstrip("/").split("/")[-1].removesuffix(".qcow2") or snap_lv

    log.info("Deleting snapshot %s (%s)", snapshot_id, backend)
    try:
        if backend == "lvm":
            lvm.delete(snap_lv)
        elif backend == "ceph":
            if args.get("path"):  # no path: the snapshot never got created on the backend
                ceph.delete_snapshot(args["path"])
        else:
            nfs.delete(snap_lv)
    except Exception as exc:
        log.warning("Backend delete for snapshot %s: %s", snapshot_id, exc)
    _drop_kept_volume(backend, args.get("kept_volume") or "")

    conductor_delete_snapshot(snapshot_id)
    log.info("Snapshot %s deleted", snapshot_id)


def handle_create_cgsnapshot(args: dict) -> None:
    """
    Create snapshots for all volumes in a consistency group.

    Strategy:
    - LVM: loop over each volume and create an LVM snapshot sequentially.
    - Ceph: loop similarly (rbd group snapshot would be ideal but requires
      the group feature enabled; sequential is safe for lab use).
    - NFS: one copy per volume, in the same loop.

    On failure, the CGSnapshot record is marked as 'error' via conductor.
    Individual volume snapshots that already completed are preserved.
    """
    cgsnapshot_id = args["cgsnapshot_id"]
    volumes       = args.get("volumes", [])

    log.info("Creating CGSnapshot %s for %d volumes", cgsnapshot_id, len(volumes))

    failed = []
    created_snap_ids = []

    for vol in volumes:
        volume_id  = vol["volume_id"]
        vol_name   = vol.get("name", volume_id)
        backend    = vol.get("backend", "lvm")
        size_gb    = int(vol.get("size_gb", 1))
        path       = vol.get("path", "")

        # Derive a unique snap name embedding both the CG snap ID and the volume ID
        snap_suffix = f"{cgsnapshot_id[:8]}-{volume_id[:8]}"
        snap_name   = f"cgsnap-{snap_suffix}"
        snap_lv     = f"snap-{snap_suffix.replace('-', '')[:20]}"

        # LV name from the volume path or standard naming
        source_lv = path.split("/")[-1] if path else _lv_name(volume_id)

        log.info("  snapshotting vol %s (%s) as %s", vol_name, backend, snap_name)
        try:
            if backend == "lvm":
                snap_path = lvm.snapshot(source_lv, snap_lv, max(1, size_gb // 10))
            elif backend == "ceph":
                snap_path = ceph.snapshot(source_lv, snap_lv, 1)
            elif backend == "nfs":  # the path of an NFS volume is the file; the driver adds the .qcow2 itself
                snap_path = _nfs_snapshot(source_lv.removesuffix(".qcow2"), snap_lv, 1, vol.get("server"))
            else:
                raise ValueError(f"Unknown backend: {backend}")

            # Record this individual snapshot in DB via conductor
            _rpc.cast("conductor", "create_snapshot_record", {
                "snapshot_id": f"{cgsnapshot_id}-{volume_id}",
                "name":        snap_name,
                "volume_id":   volume_id,
                "size_gb":     size_gb,
                "status":      "available",
                "path":        snap_path,
                "backend":     backend,
            })
            created_snap_ids.append(snap_name)
        except Exception as exc:
            log.error("  Failed to snapshot vol %s: %s", vol_name, exc)
            failed.append(volume_id)

    # Update CGSnapshot status
    final_status = "error" if failed else "available"
    _rpc.cast("conductor", "update_cgsnapshot", {
        "cgsnapshot_id": cgsnapshot_id,
        "status":        final_status,
    })
    if failed:
        log.warning("CGSnapshot %s completed with errors for volumes: %s", cgsnapshot_id, failed)
    else:
        log.info("CGSnapshot %s completed successfully (%d snapshots)", cgsnapshot_id, len(created_snap_ids))



def handle_migrate_volume(args: dict) -> None:
    """
    Migrate a volume to a different backend/host.

    Strategy (cold migration only — volume must be 'available'):
      1. Create a new volume on the target backend.
      2. Copy data from source to destination using qemu-img (LVM→LVM),
         rbd export/import (Ceph→Ceph), or qemu-img convert (cross-backend).
      3. Update DB via conductor to point to new path/backend.
      4. Delete the old volume from the source backend.

    On any failure, the volume is reset to 'available' with an error note,
    so the original data remains intact.
    """
    volume_id   = args["volume_id"]
    volume_name = args.get("name", volume_id)
    backend     = args.get("backend", "lvm")
    size_gb     = int(args.get("size_gb", 1))
    target_host = args.get("target_host", "")

    # Parse target backend from the host string (e.g. "block_store@ceph#ceph" → "ceph")
    # Format is "service@driver#pool" (OpenStack convention)
    target_backend = backend  # default: same backend
    if "#" in target_host:
        target_backend = target_host.split("#")[-1].lower()
    elif "@" in target_host:
        target_backend = target_host.split("@")[-1].lower()

    log.info(
        "Migrating volume %s (%s, %d GB): %s → host=%s (backend=%s)",
        volume_id, volume_name, size_gb, backend, target_host, target_backend
    )

    source_lv = _lv_name(volume_id)
    # Destination LV uses same naming (same volume_id, different VG/pool conceptually)

    try:
        new_path = ""
        cross_backend = False

        # ── LVM → LVM (same node, different VG): use qemu-img dd ──────────
        if backend == "lvm" and target_backend == "lvm":
            # Create new LV on the same VG (represents migration to a fresh thin pool)
            dest_lv_name = f"vol-mig-{volume_id.replace('-', '')[:20]}"
            lvm.create(dest_lv_name, size_gb)
            new_path = f"/dev/{LVM_VG_NAME}/{dest_lv_name}"
            # Copy using dd via subprocess
            source_dev = f"/dev/{LVM_VG_NAME}/{source_lv}"
            dest_dev   = new_path
            log.info("Copying %s → %s via dd", source_dev, dest_dev)
            run(["dd", f"if={source_dev}", f"of={dest_dev}", "bs=4M", "status=none"], timeout=3600)
            # Delete old LV
            try:
                lvm.delete(source_lv)
            except Exception as del_exc:
                log.warning("Could not delete source LV %s: %s", source_lv, del_exc)

        # ── Ceph → Ceph: use rbd export/import with new name ──────────────
        elif backend == "ceph" and target_backend == "ceph":
            dest_rbd_name = f"vol-mig-{volume_id.replace('-', '')[:20]}"
            log.info("Ceph rbd copy: %s → %s", source_lv, dest_rbd_name)
            run(["rbd", "copy", "--pool", CEPH_POOL, source_lv, dest_rbd_name], timeout=3600)
            new_path = f"rbd:{CEPH_POOL}/{dest_rbd_name}"
            # Delete old image (non-fatal)
            try:
                ceph.delete(source_lv)
            except Exception as del_exc:
                log.warning("Could not delete source Ceph image %s: %s", source_lv, del_exc)

        # ── Cross-backend: export to temp file, import on destination ─────
        else:
            log.info("Cross-backend migration %s → %s via temp file", backend, target_backend)
            cross_backend = True
            # the standard name on the new backend, so delete, extend and export find the volume there afterwards
            created = False
            # a directory of its own, not a file made beforehand: `rbd export` refuses to write to a path that exists
            tmp_dir = tempfile.mkdtemp(prefix="cloudx-migrate-")
            tmp_path = os.path.join(tmp_dir, "volume.raw")
            try:
                # Export from source
                if backend == "lvm":
                    source_dev = f"/dev/{LVM_VG_NAME}/{source_lv}"
                    run(["qemu-img", "convert", "-f", "raw", "-O", "raw", source_dev, tmp_path], timeout=3600)
                elif backend == "ceph":
                    run(["rbd", "export", "--pool", CEPH_POOL, source_lv, tmp_path], timeout=3600)

                # Import to destination
                if target_backend == "lvm":
                    created = True
                    lvm.create(source_lv, size_gb)
                    dest_dev = f"/dev/{LVM_VG_NAME}/{source_lv}"
                    run(["qemu-img", "convert", "-f", "raw", "-O", "raw", tmp_path, dest_dev], timeout=3600)
                    new_path, new_host = dest_dev, BLOCK_STORE_HOST   # this node owns the LV now
                elif target_backend == "ceph":
                    created = True
                    run(["rbd", "import", "--pool", CEPH_POOL, tmp_path, source_lv], timeout=3600)
                    new_path, new_host = f"rbd:{CEPH_POOL}/{source_lv}", None   # an RBD image has no home node
            except Exception:
                if created:   # do not leave the half-made copy behind; the old volume is untouched
                    try:
                        _delete_backing(target_backend, volume_id)
                    except Exception as clean_exc:
                        log.warning("Could not remove the partial copy of %s on %s: %s", volume_id, target_backend, clean_exc)
                raise
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        # Update DB: new path, new backend, status = available
        conductor_update_volume(volume_id, {
            "status":  "available",
            "path":    new_path,
            "backend": target_backend,
            "error_message": None,
            **({"host": new_host} if cross_backend else {}),
        })
        log.info("Volume %s migrated successfully to %s (path=%s)", volume_id, target_host, new_path)
        if cross_backend:   # the record points at the copy now: the old volume is not needed
            try:
                _delete_backing(backend, volume_id)
            except Exception as del_exc:
                log.warning("Could not delete the old %s volume of %s: %s", backend, volume_id, del_exc)

    except Exception as exc:
        log.error("Migration failed for volume %s: %s", volume_id, exc, exc_info=True)
        # Reset to available so user can retry — data is still on original backend
        conductor_update_volume(volume_id, {
            "status":        "available",
            "error_message": f"Migration to {target_host} failed: {exc}",
        })


# ── Online migration of an attached volume ────────────────────────────────────
# block-store API casts migrate_volume_online here; this worker makes the new volume and casts the copy to the compute worker
# of the server's node; that worker casts finish_online_migration (to the worker that owns the old volume) or
# abort_online_migration (to the worker that owns the new one).

def _online_error(volume_id: str, error: str) -> None:
    conductor_update_volume(volume_id, {"status": "in-use", "error_message": f"online migration failed: {error}"})


def _node_move_refusal(args: dict, lv: str) -> str | None:
    """Why this node cannot make the new LV of an LVM -> LVM move, or None."""
    if args.get("node") != BLOCK_STORE_HOST or args.get("source_host") in (None, BLOCK_STORE_HOST):
        return "the target must be a different backend (lvm or ceph), or another storage node named in `node`"
    if lvm.exists(lv):   # lvm.create removes a same-named LV, and this one may be the copy kept after an earlier failure
        return f"{BLOCK_STORE_HOST} already has an LV {lv}; check that nothing uses it and remove it first"
    return None


def _guest_disk_size(args: dict) -> int:
    """Bytes the guest sees of an attached disk, asked of the compute worker that runs it. A worker too old to know the question
    does not answer, which also keeps it from copying an encrypted disk into a plain one."""
    reply = _rpc.call(host_queue("compute", args["compute_host"]), "guest_disk_size", {
        "libvirt_domain_name": args.get("libvirt_domain_name"), "target_dev": args.get("target_dev"),
        "volume_id": args["volume_id"]}, timeout=120)
    size = (reply or {}).get("bytes")
    if not size:
        raise RuntimeError("the compute worker does not know the size of the guest's disk")
    return int(size)


def handle_migrate_volume_online(args: dict) -> None:
    volume_id = args["volume_id"]
    source, target = args.get("backend", "lvm"), args.get("target_backend", "")
    size_gb = int(args["size_gb"])
    lv = _lv_name(volume_id)   # the standard name on the new backend, so delete, extend and export find it later
    if source == target == "lvm":
        refusal = _node_move_refusal(args, lv)
    elif target not in ("lvm", "ceph", "nfs") or target == source:
        refusal = f"the target must be a different backend (lvm, ceph or nfs), not '{target}'"
    elif target == "lvm" and lvm.exists(lv):   # lvm.create removes it and its snapshots; it may be an old volume that stayed
        refusal = f"{BLOCK_STORE_HOST} already has an LV {lv}; check that nothing uses it and remove it first"
    elif target == "nfs" and nfs.exists(lv):   # nfs.create removes a same-named file, and this one may be a copy kept after a failure
        refusal = f"the NFS share already has a file {lv}.qcow2; check that nothing uses it and remove it first"
    else:
        refusal = None
    if refusal:
        _online_error(volume_id, refusal)
        return
    key_id = args.get("encryption_key_id")
    try:
        host = BLOCK_STORE_HOST if target == "lvm" else None   # an RBD image and a file on the NFS share have no home node
        if key_id:
            path = luks.create_exact(target, lv, size_gb, _guest_disk_size(args), key_id)
        elif target == "ceph":
            path = ceph.create(lv, size_gb)
        elif target == "nfs":
            path = nfs.create(lv, size_gb)
        else:
            path = lvm.create(lv, size_gb)
        if target == "ceph":
            if args.get("max_iops") or args.get("max_throughput"):
                try:
                    ceph.set_qos(lv, max_iops=args.get("max_iops"), max_throughput_mbps=args.get("max_throughput"))
                except Exception as qos_exc:
                    log.warning("Ceph QoS apply failed for volume %s: %s (the volume is still usable)", volume_id, qos_exc)
        log.info("Online migration of %s: new %s volume at %s", volume_id, target, path)
        _rpc.cast(host_queue("compute", args["compute_host"]), "migrate_attached_volume", {
            "id": args.get("id"), "libvirt_domain_name": args.get("libvirt_domain_name"),
            "volume": {"volume_id": volume_id, "path": args.get("path"), "backend": source, "host": args.get("source_host"),
                       "target_dev": args.get("target_dev"),
                       **{k: args[k] for k in ("max_iops", "max_throughput", "encryption_key_id") if args.get(k)}},
            "new_volume": {"volume_id": volume_id, "path": path, "backend": target, "host": host},
            "root": bool(args.get("root")),
        })
    except Exception as exc:
        log.error("Online migration of %s could not start: %s", volume_id, exc, exc_info=True)
        _online_error(volume_id, str(exc))


def _delete_backing(backend: str, volume_id: str) -> None:
    lv = _lv_name(volume_id)
    if backend == "lvm":
        if ISCSI_EXPORT:
            iscsi.remove(lv)   # an exported LV is busy until its target is gone
        lvm.delete(lv)
    elif backend == "ceph":
        ceph.delete(lv)
    elif backend == "nfs":
        nfs.delete(lv)
    else:
        raise RuntimeError(f"cannot delete a volume of backend '{backend}'")


DROP_CHECKS = 12          # reads of the volume's record before the source keeps its old LV
DROP_CHECK_SECONDS = 5


def _copy_seconds(size_gb: int) -> int:
    return max(3600, size_gb * 120)   # 120 s per GB: about 8 MB/s at the slowest before the copy counts as hung


def handle_move_volume_to_node(args: dict) -> None:
    """Make a detached LVM volume's LV here, a copy of the one on `source_host`: the source exports it to this node over
    iSCSI, this node copies it, then the record names this node and the source is told to drop its LV. On any failure the
    new LV goes and the volume stays where it was (`available`, with the reason)."""
    volume_id, source = args["volume_id"], args["source_host"]
    size_gb, lv = int(args["size_gb"]), _lv_name(volume_id)
    if lvm.exists(lv):   # lvm.create would remove it, and it may be the copy kept after an earlier failure
        conductor_update_volume(volume_id, {"status": "available", "error_message":
                                f"move failed: {BLOCK_STORE_HOST} already has an LV {lv}; check that nothing uses it and remove it first"})
        return
    me, info, dev, path, error = None, None, None, None, None
    try:
        me = iscsi_initiator.initiator_iqn()
        info = _rpc.call(host_queue("block-store", source), "export_volume", {"volume_id": volume_id, "initiator_iqn": me}, timeout=120)
        if info.get("error"):
            raise RuntimeError(f"{source} did not export the volume: {info['error']}")
        dev = iscsi_initiator.login(info["portal"], info["target_iqn"], info.get("lun", 0))
        path = lvm.create(lv, size_gb)
        lvm.fit(lv, str(dev))
        log.info("Moving volume %s from %s: copying %s to %s", volume_id, source, dev, path)
        run(["dd", f"if={dev}", f"of={path}", "bs=4M", "conv=fsync", "status=none"], timeout=_copy_seconds(size_gb))
    except Exception as exc:
        error = str(exc) or type(exc).__name__
        log.error("Moving volume %s from %s failed: %s", volume_id, source, error, exc_info=True)
        if path:
            try:
                lvm.delete(lv)
            except Exception as del_exc:
                log.warning("Could not remove the new LV %s after the failed move: %s", lv, del_exc)
    finally:
        if dev:
            iscsi_initiator.logout(info["portal"], info["target_iqn"])
        if info and not info.get("error"):
            try:
                _rpc.call(host_queue("block-store", source), "unexport_volume", {"volume_id": volume_id, "initiator_iqn": me}, timeout=120)
            except Exception as exc:
                log.warning("Volume %s: %s kept its export to %s: %s", volume_id, source, me, exc)
    if error:
        conductor_update_volume(volume_id, {"status": "available", "error_message": f"move to {BLOCK_STORE_HOST} failed: {error}"})
        return
    conductor_update_volume(volume_id, {"status": "available", "host": BLOCK_STORE_HOST, "path": path, "error_message": None})
    _rpc.cast(host_queue("block-store", source), "drop_moved_volume",
              {"volume_id": volume_id, "new_host": BLOCK_STORE_HOST, "new_path": path})
    log.info("Volume %s moved from %s to %s", volume_id, source, BLOCK_STORE_HOST)


def _volume_record(volume_id: str) -> dict | None:
    """block-store's record of the volume, or None when it cannot be read."""
    try:
        r = requests.get(f"{catalog.url('volume').rstrip('/')}/internal/volumes/{volume_id}", headers=internal_headers(), timeout=10)
        r.raise_for_status()
        return r.json()
    except Exception as exc:
        log.warning("Cannot read the record of volume %s: %s", volume_id, exc)
        return None


def handle_drop_moved_volume(args: dict) -> None:
    """On the node a volume left: remove its old LV, but only once block-store's record names the new node and path (the
    record is updated by a cast that can arrive later). Never the LV the record says is this node's."""
    volume_id, new_host, new_path = args["volume_id"], args["new_host"], args["new_path"]
    if new_host == BLOCK_STORE_HOST:
        log.error("Volume %s: asked to drop the LV of a volume that moved to this node itself; nothing removed", volume_id)
        return
    for attempt in range(DROP_CHECKS):
        record = _volume_record(volume_id)
        if record and record.get("host") == new_host and record.get("path") == new_path:
            break
        time.sleep(DROP_CHECK_SECONDS)
    else:
        log.warning("Volume %s: its record does not name %s yet; the old LV %s is kept here, remove it by hand once it "
                    "does", volume_id, new_host, _lv_name(volume_id))
        return
    try:
        _delete_backing("lvm", volume_id)
        log.info("Volume %s moved to %s: old LV removed", volume_id, new_host)
    except Exception as exc:
        log.warning("Volume %s moved to %s, but the old LV was not removed: %s", volume_id, new_host, exc)


KEPT_PREFIX = "old-"


def _keep_for_snapshots(volume_id: str, backend: str, rename: bool = True) -> bool:
    """Whether the old volume must stay: its snapshots on LVM or Ceph depend on it. It then gets another name, which frees its own
    for a move back, and the snapshots' records learn the name and the node. When that fails it stays as it is."""
    if backend not in ("lvm", "ceph"):
        return False   # an NFS snapshot is a file of its own
    lv, driver = _lv_name(volume_id), lvm if backend == "lvm" else ceph
    kept = f"{KEPT_PREFIX}{lv.removeprefix('vol-')}-{uuid.uuid4().hex[:8]}" if rename else None
    renamed = False
    try:
        if not driver.has_snapshots(lv):
            return False
        if rename:
            if backend == "lvm" and ISCSI_EXPORT:
                iscsi.remove(lv)   # an export goes by the name
            driver.rename(lv, kept)
            renamed = True
        _rpc.call("conductor", "keep_moved_volume", {
            "volume_id": volume_id, "backend": backend, "host": BLOCK_STORE_HOST if backend == "lvm" else None,
            "name": lv, "kept_volume": kept}, timeout=60)
        log.info("Volume %s moved: its old %s volume is kept for its snapshots as %s", volume_id, backend, kept or lv)
    except Exception as exc:
        log.error("Volume %s moved: its old %s volume %s is not deleted, it may have snapshots: %s", volume_id, backend, lv, exc)
        if renamed:
            try:
                driver.rename(kept, lv)
            except Exception as back_exc:
                log.error("Could not rename %s back to %s: %s", kept, lv, back_exc)
    return True


def _drop_kept_volume(backend: str, kept: str) -> None:
    """The last snapshot of a volume kept after a move is gone: so is the reason to keep it."""
    if backend not in ("lvm", "ceph") or not kept.startswith(KEPT_PREFIX):
        return
    driver = lvm if backend == "lvm" else ceph
    try:
        if driver.has_snapshots(kept):
            return
        driver.delete(kept)
        log.info("Deleted %s, kept after a move: its last snapshot is gone", kept)
    except Exception as exc:
        log.warning("Could not delete %s, kept after a move: %s", kept, exc)


def handle_finish_online_migration(args: dict) -> None:
    """The guest writes to the new volume: the record follows it, then the old volume is deleted (unless a failure after the
    pivot left its name in the guest's saved definition, `keep_source`)."""
    volume_id, old, new = args["volume_id"], args.get("old") or {}, args["new"]
    backend, keep_source = old.get("backend", "lvm"), bool(args.get("keep_source"))
    kept = _keep_for_snapshots(volume_id, backend, rename=not keep_source)   # before the volume leaves `migrating`
    conductor_update_volume(volume_id, {"status": "in-use", "path": new["path"], "backend": new["backend"], "host": new.get("host"),
                                        "error_message": args.get("warning")})
    if keep_source:
        log.warning("Volume %s moved but its old volume %s was kept: %s", volume_id, old.get("path"), args.get("warning"))
        return
    if kept:
        return
    try:
        _delete_backing(backend, volume_id)
        log.info("Online migration of %s done: old %s volume deleted", volume_id, old.get("backend"))
    except Exception as exc:
        log.warning("Online migration of %s done, but the old volume was not deleted: %s", volume_id, exc)


def handle_abort_online_migration(args: dict) -> None:
    """The copy failed, or was cancelled on request (`cancelled`), and the guest is still on the old volume: delete the new
    one and put the record back."""
    volume_id, new = args["volume_id"], args.get("new") or {}
    try:
        _delete_backing(new.get("backend", ""), volume_id)
    except Exception as exc:
        log.warning("Could not delete the new volume of the failed migration of %s: %s", volume_id, exc)
    if args.get("cancelled"):
        log.info("Online migration of %s cancelled on request; the new volume is deleted", volume_id)
        conductor_update_volume(volume_id, {"status": "in-use", "error_message": "online migration cancelled on request"})
        return
    _online_error(volume_id, args.get("error", "unknown error"))


# ═══════════════════════════════════════════════════════════════════════════════
# Volume backup → MinIO/S3 (Block Store S3 backup driver)
# ═══════════════════════════════════════════════════════════════════════════════

def _mc_env() -> dict[str, str]:
    """mc reads the `cloudx` alias from MC_HOST_cloudx, so the credentials never appear on a command line (`ps`)."""
    endpoint = MINIO_ENDPOINT if "://" in MINIO_ENDPOINT else f"http://{MINIO_ENDPOINT}"
    scheme, rest = endpoint.split("://", 1)
    creds = f"{quote(MINIO_ACCESS_KEY, safe='')}:{quote(MINIO_SECRET_KEY, safe='')}"
    return {**os.environ, "MC_HOST_cloudx": f"{scheme}://{creds}@{rest}"}


def _mc(args: list[str], **kwargs):
    return run(["mc", *args], env=_mc_env(), secrets=[MINIO_SECRET_KEY, quote(MINIO_SECRET_KEY, safe="")], **kwargs)


def _mc_alias() -> None:
    """Make sure the backup bucket exists (the `cloudx` mc alias itself comes from the environment, see _mc_env)."""
    _mc(["mb", "--ignore-existing", f"cloudx/{BACKUP_BUCKET}"], check=False)


def _export_volume_to_file(volume_path: str, backend: str, dest_file: str) -> None:
    """Export a volume's raw data to a local file using the right backend tool."""
    if backend == "ceph":
        # volume_path like rbd:pool/image → strip prefix to pool/image
        rbd_name = volume_path.replace("rbd:", "").split("/", 1)[-1]
        Path(dest_file).unlink(missing_ok=True)  # rbd export will not write over a file ("File exists"); callers pass one they made
        run(["rbd", "export", "--pool", CEPH_POOL, rbd_name, dest_file], timeout=7200)
    else:  # lvm (volume_path is a device like /dev/vg/vol-xxx)
        run(["qemu-img", "convert", "-f", "raw", "-O", "raw", volume_path, dest_file], timeout=7200)


def _import_file_to_volume(src_file: str, backend: str, volume_id: str, size_gb: int, encrypted: bool = False) -> str:
    """Import a local raw file into a freshly created volume; return its path. An encrypted backup is a LUKS container that the
    Ceph image already holds in full: it is not resized."""
    if backend == "nfs":
        return nfs.restore(_lv_name(volume_id), src_file)
    if backend == "ceph":
        rbd_name = _lv_name(volume_id)
        ceph.create_from_source(rbd_name, src_file, size_gb, keep_size=encrypted, source_raw=True)
        return f"rbd:{CEPH_POOL}/{rbd_name}"
    else:
        lv = _lv_name(volume_id)
        lvm.create(lv, size_gb)
        if encrypted:
            lvm.fit(lv, src_file)
        dev = f"/dev/{LVM_VG_NAME}/{lv}"
        run(["qemu-img", "convert", "-f", "raw", "-O", "raw", src_file, dev], timeout=7200)
        return dev


def handle_backup_volume(args: dict) -> None:
    """Export a volume and upload it to the backup bucket in MinIO."""
    backup_id   = args["backup_id"]
    backend     = args.get("backend", "lvm")
    object_key  = args["object_key"]

    log.info("Backing up volume %s (%s) → %s/%s", args.get("volume_id"), backend, BACKUP_BUCKET, object_key)
    try:
        _upload_backup(args, f"cloudx/{BACKUP_BUCKET}/{object_key}")
        # only now, without the snapshot: a volume may be deleted or moved once its backup is done
        conductor_update_backup(backup_id, {"status": "available", "object_key": object_key})
        log.info("Backup %s uploaded to %s/%s", backup_id, BACKUP_BUCKET, object_key)
    except Exception as exc:
        log.error("Backup %s failed: %s", backup_id, exc, exc_info=True)
        conductor_mark_backup_error(backup_id, str(exc))


def _upload_backup(args: dict, target: str) -> None:
    """Upload the volume as it is at one moment (crash-consistent: a volume in use changes under a plain copy), from a snapshot that
    is removed again."""
    backend, volume_path = args.get("backend", "lvm"), args.get("volume_path", "")
    name, snap_name = volume_path.split("/")[-1], _snap_lv_name(args["backup_id"])
    tmp = snap = None
    try:
        _mc_alias()
        with tempfile.NamedTemporaryFile(suffix=".raw", delete=False) as f:
            tmp = f.name
        source = volume_path
        if backend == "nfs":
            snap = snap_name   # also when the copy fails: it may have left a file
            source = _nfs_snapshot(name.removesuffix(".qcow2"), snap, 1, args.get("server"))
        elif backend == "lvm":
            snap = snap_name
            source = lvm.snapshot(name, snap, max(1, -(-int(args.get("size_gb", 1)) // 5)))
        elif backend == "ceph":
            source = snap = ceph.snapshot(name, snap_name)
        if backend != "nfs":   # an NFS snapshot is a qcow2 file, uploaded as it is
            _export_volume_to_file(source, backend, tmp)
            source = tmp
        _mc(["cp", source, target], timeout=7200)
    finally:
        if tmp:
            Path(tmp).unlink(missing_ok=True)
        if snap:
            try:
                {"nfs": nfs.delete, "ceph": ceph.delete_snapshot}.get(backend, lvm.delete)(snap)
            except Exception as exc:  # best-effort; a leftover snapshot is logged
                log.warning("could not remove backup snapshot %s: %s", snap, exc)


def handle_restore_backup(args: dict) -> None:
    """Download a backup object from MinIO and import it into a new volume."""
    backup_id  = args["backup_id"]
    object_key = args["object_key"]
    backend    = args.get("backend", "lvm")
    volume_id  = args["volume_id"]
    size_gb    = int(args.get("size_gb", 1))

    log.info("Restoring backup %s → volume %s (%s)", backup_id, volume_id, backend)
    tmp = None
    try:
        _mc_alias()
        with tempfile.NamedTemporaryFile(suffix=".raw", delete=False) as f:
            tmp = f.name
        _mc(["cp", f"cloudx/{BACKUP_BUCKET}/{object_key}", tmp], timeout=7200)
        new_path = _import_file_to_volume(tmp, backend, volume_id, size_gb, encrypted=bool(args.get("encrypted")))
        if _deleted_meanwhile(volume_id):
            return handle_delete_volume(args)
        conductor_update_volume(volume_id, {"status": "available", "path": new_path})
        log.info("Backup %s restored into volume %s at %s", backup_id, volume_id, new_path)
    except Exception as exc:
        log.error("Restore of backup %s failed: %s", backup_id, exc, exc_info=True)
        conductor_mark_volume_error(volume_id, f"restore failed: {exc}")
    finally:
        if tmp:
            Path(tmp).unlink(missing_ok=True)


def handle_pool_stats(args: dict) -> dict:
    """RPC call from block-store: size and free space of this node's volume group."""
    return {"host": BLOCK_STORE_HOST, "backend": "lvm", **lvm.capacity()}


def handle_export_volume(args: dict) -> dict:
    """RPC call from a compute-worker: let its iSCSI initiator log in to the volume. Returns the connection info."""
    if not ISCSI_EXPORT:
        raise RuntimeError("iSCSI export is not enabled on this storage node (ISCSI_EXPORT=true)")
    lv = _lv_name(args["volume_id"])
    info = iscsi.export(lv, lvm.device_path(lv), args["initiator_iqn"])
    log.info("Exported %s to %s", lv, args["initiator_iqn"])
    return info


def handle_unexport_volume(args: dict) -> dict:
    """RPC call from a compute-worker that logged out: revoke its access."""
    if not ISCSI_EXPORT:
        return {}
    lv = _lv_name(args["volume_id"])
    iscsi.unexport(lv, args["initiator_iqn"])
    log.info("Unexported %s from %s", lv, args["initiator_iqn"])
    return {}
def handle_fence_volume(args: dict) -> dict:
    """RPC call from block-store for a Ceph volume of a dead compute node: blocklist the clients that have it open."""
    result = ceph.fence(_lv_name(args["volume_id"]))
    log.info("Fenced Ceph volume %s: %s", args["volume_id"], result)
    return {"result": result}


def handle_set_volume_qos(args: dict) -> dict:
    """Cast from block-store when a volume type's limits changed: replace the limits an RBD image holds."""
    image = _lv_name(args["volume_id"])
    max_iops, max_throughput = args.get("max_iops"), args.get("max_throughput")
    ceph.clear_qos(image)
    if max_iops or max_throughput:
        ceph.set_qos(image, max_iops=max_iops, max_throughput_mbps=max_throughput)
    log.info("Ceph QoS of %s now iops=%s MB/s=%s", image, max_iops, max_throughput)
    return {}


def _require_nfs_fence() -> None:
    if not STORAGE_NFS_FENCE:
        raise RuntimeError("this worker is not the NFS fence worker (STORAGE_NFS_FENCE is not true)")


def handle_fence_nfs_client(args: dict) -> dict:
    """RPC call from block-store for NFS volumes of a dead compute node: block its address, expire its NFS clients."""
    _require_nfs_fence()
    return {"result": nfs_fence.fence(args["address"])}


def handle_unfence_nfs_client(args: dict) -> dict:
    """RPC call from block-store when `cloudx ha reset` brings a fenced node back."""
    _require_nfs_fence()
    nfs_fence.unfence(args["address"])
    return {}


def handle_delete_backup(args: dict) -> None:
    """Remove a backup object from MinIO and delete its DB record."""
    backup_id  = args["backup_id"]
    object_key = args.get("object_key")
    log.info("Deleting backup %s (%s)", backup_id, object_key)
    try:
        if object_key:
            _mc_alias()
            _mc(["rm", f"cloudx/{BACKUP_BUCKET}/{object_key}"], check=False)
    except Exception as exc:
        log.warning("Backup object delete for %s: %s", backup_id, exc)
    conductor_delete_backup(backup_id)


# ═══════════════════════════════════════════════════════════════════════════════
# Handler dispatch table
# ═══════════════════════════════════════════════════════════════════════════════

def _parse_replication_peers() -> dict[str, str]:
    peers = {}
    for entry in REPLICATION_PEERS.split(","):
        if "=" in entry:
            parts = entry.split("=", 1)
            k, v = parts[0].strip(), parts[1].strip()
            if k and v:
                peers[k] = v
    return peers


def _build_allowed_peer() -> Callable[[str], bool]:
    peer_map = _parse_replication_peers()
    resolved_ips = set()
    for host_val in peer_map.values():
        try:
            resolved_ips.add(socket.gethostbyname(host_val))
        except Exception:  # best-effort: unresolvable replication peer host ignored at startup
            pass

    def _allowed(ip: str) -> bool:
        if ip in ("127.0.0.1", "::1", "localhost"):
            return True
        for h, target in peer_map.items():
            if ip == target or h == ip:
                return True
            try:
                if socket.gethostbyname(target) == ip:
                    return True
            except Exception:  # best-effort: peer IP resolution check
                pass
        if ip in resolved_ips:
            return True
        return False

    return _allowed


def _maybe_start_receiver() -> None:
    if STORAGE_LVM_DRIVER and INTERNAL_TOKEN:
        try:
            replication.serve(REPLICATION_PORT, INTERNAL_TOKEN, _build_allowed_peer())
            log.info("Replication receiver started on port %d", REPLICATION_PORT)
        except Exception as exc:
            log.warning("Failed to start replication receiver: %s", exc)


def handle_replica_create(args: dict) -> None:
    volume_id = args["volume_id"]
    size_gb = int(args["size_gb"])
    sync_from = args.get("sync_from")
    try:
        lvm.replica_create(volume_id, size_gb)
        if sync_from:
            try:
                _rpc.cast(host_queue("block-store", sync_from), "replica_sync", {
                    "volume_id": volume_id,
                    "size_gb": size_gb,
                    "target_host": BLOCK_STORE_HOST,
                })
            except Exception as exc:
                log.error("Failed to cast replica_sync to %s: %s", sync_from, exc)
                conductor_update_volume(volume_id, {"replication_status": "error"})
    except Exception as exc:
        log.error("Failed to create replica %s: %s", volume_id, exc, exc_info=True)
        conductor_update_volume(volume_id, {"replication_status": "error"})


def handle_replica_sync(args: dict) -> None:
    volume_id = args["volume_id"]
    size_gb = int(args.get("size_gb", 1))
    target_host = args.get("target_host")

    if not INTERNAL_TOKEN:
        log.warning("Replica sync refused: INTERNAL_TOKEN is empty")
        try:
            conductor_update_volume(volume_id, {"replication_status": "error"})
        except Exception:  # best-effort: conductor update failure ignored
            pass
        return

    peer_map = _parse_replication_peers()
    target_addr = peer_map.get(target_host, target_host)
    try:
        target_ip = socket.gethostbyname(target_addr)
    except Exception as exc:
        log.error("Could not resolve replication target host %s: %s", target_host, exc)
        try:
            conductor_update_volume(volume_id, {"replication_status": "error"})
        except Exception:  # best-effort: conductor update failure ignored
            pass
        return

    snap_name = f"repsnap-{volume_id}-{int(time.time())}"
    source_lv = _lv_name(volume_id)
    try:
        snap_path = lvm.snapshot(source_lv, snap_name, max(1, size_gb // 5))
        try:
            actual_size = replication._lv_size(snap_path)
            replication.send(snap_path, volume_id, actual_size, target_ip, REPLICATION_PORT, INTERNAL_TOKEN)
            try:
                conductor_update_volume(volume_id, {
                    "replication_status": "synced",
                    "last_replicated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                })
            except Exception:  # best-effort: conductor update failure ignored
                pass
        except Exception as exc:
            log.error("Replication send failed: %s", exc)
            try:
                conductor_update_volume(volume_id, {"replication_status": "error"})
            except Exception:  # best-effort: conductor update failure ignored
                pass
        finally:
            try:
                lvm.delete(snap_name)
            except Exception:  # best-effort: snapshot cleanup on replication failure
                pass
    except Exception as exc:
        log.error("Replica sync snapshot creation failed: %s", exc)
        try:
            if lvm.exists(snap_name):
                lvm.delete(snap_name)
        except Exception:  # best-effort: snapshot cleanup
            pass
        try:
            conductor_update_volume(volume_id, {"replication_status": "error"})
        except Exception:  # best-effort: conductor update failure ignored
            pass


def handle_replica_promote(args: dict) -> None:
    volume_id = args["volume_id"]
    volume_name = _lv_name(volume_id)
    try:
        path = lvm.replica_promote(volume_id, volume_name)
        conductor_update_volume(volume_id, {
            "replication_status": "failed-over",
            "host": BLOCK_STORE_HOST,
            "path": path,
        })
    except Exception as exc:
        log.error("Failed to promote replica %s: %s", volume_id, exc, exc_info=True)
        conductor_update_volume(volume_id, {"replication_status": "error"})


def handle_replica_delete(args: dict) -> None:
    volume_id = args["volume_id"]
    try:
        lvm.replica_delete(volume_id)
    except Exception as exc:
        log.warning("Failed to delete replica %s: %s", volume_id, exc)


HANDLERS = {
    "export_volume":    handle_export_volume,
    "pool_stats":       handle_pool_stats,
    "move_volume_to_node": handle_move_volume_to_node,
    "drop_moved_volume":   handle_drop_moved_volume,
    "unexport_volume":  handle_unexport_volume,
    "fence_volume":     handle_fence_volume,
    "set_volume_qos":   handle_set_volume_qos,
    "fence_nfs_client": handle_fence_nfs_client,
    "unfence_nfs_client": handle_unfence_nfs_client,
    "create_volume":    handle_create_volume,
    "delete_volume":    handle_delete_volume,
    "extend_volume":    handle_extend_volume,
    "revert_volume":    handle_revert_volume,
    "migrate_volume":   handle_migrate_volume,
    "migrate_volume_online":   handle_migrate_volume_online,
    "finish_online_migration": handle_finish_online_migration,
    "abort_online_migration":  handle_abort_online_migration,
    "create_snapshot":  handle_create_snapshot,
    "delete_snapshot":  handle_delete_snapshot,
    "create_cgsnapshot": handle_create_cgsnapshot,
    "backup_volume":    handle_backup_volume,
    "restore_backup":   handle_restore_backup,
    "delete_backup":    handle_delete_backup,
    "replica_create":   handle_replica_create,
    "replica_sync":     handle_replica_sync,
    "replica_promote":  handle_replica_promote,
    "replica_delete":   handle_replica_delete,
}



# ═══════════════════════════════════════════════════════════════════════════════
# Startup / VG init
# ═══════════════════════════════════════════════════════════════════════════════

def _init_storage() -> None:
    if not STORAGE_LVM_DRIVER and not STORAGE_CEPH_RBD_DRIVER:
        raise RuntimeError("No storage driver enabled — set STORAGE_LVM_DRIVER=true and/or STORAGE_CEPH_RBD_DRIVER=true")

    if STORAGE_LVM_DRIVER:
        if not LVM_VG_NAME:
            raise RuntimeError("STORAGE_LVM_DRIVER=true but LVM_VG_NAME is not set")
        if not LVM_PV_NAME:
            raise RuntimeError("STORAGE_LVM_DRIVER=true but LVM_PV_NAME is not set")
        log.info("Initializing LVM VG '%s'...", LVM_VG_NAME)
        lvm.ensure_vg()
        log.info("LVM VG '%s' ready", LVM_VG_NAME)

    if STORAGE_CEPH_RBD_DRIVER:
        if not CEPH_POOL:
            raise RuntimeError("STORAGE_CEPH_RBD_DRIVER=true but CEPH_POOL is not set")
        log.info("Ceph RBD driver enabled, pool='%s'", CEPH_POOL)


# ═══════════════════════════════════════════════════════════════════════════════
# Entry point
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    log.info("=" * 60)
    log.info("cloudx block-store-worker starting (AMQP consumer)")
    log.info("  RabbitMQ: %s", RABBITMQ_URL.split("@")[-1])
    log.info("  LVM:  %s  VG=%s", STORAGE_LVM_DRIVER, LVM_VG_NAME)
    log.info("  Ceph: %s  Pool=%s", STORAGE_CEPH_RBD_DRIVER, CEPH_POOL)
    log.info("  Host: %s  iSCSI export: %s", BLOCK_STORE_HOST, ISCSI_EXPORT)
    log.info("=" * 60)

    # Initialize storage backends (LVM VG, etc.).
    # In a lab/VM environment this may fail when loop devices are not yet ready;
    # keep the worker alive so it can still process record-level RPCs such as
    # delete_volume_record via conductor.
    try:
        _init_storage()
    except Exception as exc:
        log.warning("Storage initialization failed: %s. Continuing anyway (backend ops may fail).", exc)

    # Wait for RabbitMQ
    for attempt in range(30):
        try:
            _rpc._ensure_connection()
            log.info("RabbitMQ connection OK")
            break
        except Exception as exc:
            log.warning("Waiting for RabbitMQ (%d/30): %s", attempt + 1, exc)
            time.sleep(2)
    else:
        log.error("Could not connect to RabbitMQ after 30 attempts")
        sys.exit(1)

    # Start background storage reconciler thread (same interval as compute_worker)
    from .reconciler import start_reconcile_thread  # noqa: E402
    start_reconcile_thread(_rpc)

    # Start replication receiver if LVM driver & internal token are set
    _maybe_start_receiver()

    # Own queue for what is addressed to this node (its LVM volumes) + the shared queue for the rest
    # (volumes without a host, backups in object storage).
    consumer = RPCConsumer(
        queue_name=host_queue("block-store", BLOCK_STORE_HOST),
        extra_queues=("block-store",),
        handlers=HANDLERS,
        rabbitmq_url=RABBITMQ_URL,
    )
    consumer.run()


if __name__ == "__main__":
    main()
