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
from shared import catalog  # noqa: E402
from shared.internal import internal_headers  # noqa: E402
from shared.proc import Cancelled, run, run_cancellable  # noqa: E402
from shared import iscsi_initiator, key_client  # noqa: E402
from shared.rpc import RPCClient, RPCConsumer, host_queue  # noqa: E402

from .drivers import lvm, ceph, nfs, nfs_fence, iscsi  # noqa: E402
from . import encrypted_images, images, retype  # noqa: E402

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

from . import cold_copy, luks, replica_sync, replication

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


# ═══════════════════════════════════════════════════════════════════════════════
# Backend operations
# ═══════════════════════════════════════════════════════════════════════════════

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


def _deleted_meanwhile(ref: str, kind: str = "volume") -> bool:
    """Whether block-store says that the volume or `backup` was deleted while it was being made. Not when it only cannot be asked."""
    path = "backups" if kind == "backup" else "internal/volumes"
    try:
        r = requests.get(f"{catalog.url('volume').rstrip('/')}/{path}/{ref}", headers=internal_headers(), timeout=10)
        if r.status_code == 404:
            return r.json().get("detail") == f"{kind} '{ref}' not found"   # not the 404 of a proxy or a wrong address
        return r.status_code == 200 and r.json().get("status") == "deleting"
    except Exception as exc:
        log.warning("Cannot ask whether %s %s is still wanted: %s", kind, ref, exc)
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
        if image_ref:   # a clone of the image's base on Ceph, else a conversion of the cached image file (encrypted: always)
            path = images.make_volume(lv, backend, size_gb, images.record(image_ref, image_api_url), image_api_url,
                                      key_id=key_id, lvm_type=lvm_type, encrypted_image=bool(args.get("image_encrypted")),
                                      trusted=args.get("trusted_image_certificates") or None)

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
            base = images.base_parent(lv)
            ceph.delete(lv)
            if base:   # the last volume of a deleted image takes its base along
                images.release_base(base, _image_api_url(args))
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


def _take_snapshot(args: dict, server: dict | None = None) -> str:
    """Snapshot the volume of a `create_snapshot` message; the path of the snapshot. An NFS volume in use by `server` is
    copied by its compute node."""
    volume_path = args.get("volume_path", "")
    backend     = args.get("backend", "lvm")
    cow_gb      = int(args.get("cow_gb", 1))
    snap_lv     = _snap_lv_name(args["snapshot_id"])
    # volume_path contains the device path → derive the lv name
    lv = volume_path.split("/")[-1] if volume_path else args.get("name", snap_lv)
    if backend == "nfs":  # the path of an NFS volume is the file; the driver adds the .qcow2 itself
        lv = lv.removesuffix(".qcow2")
    log.info("Creating snapshot %s from %s (%s)", args["snapshot_id"], lv, backend)
    if backend == "lvm":
        return lvm.snapshot(lv, snap_lv, cow_gb)
    if backend == "ceph":
        return ceph.snapshot(lv, snap_lv, cow_gb)
    return _nfs_snapshot(lv, snap_lv, cow_gb, server)


def handle_take_snapshot(args: dict) -> dict:
    """RPC call (a consistent group snapshot): snapshot an LVM volume of this node now; {"path": ...}."""
    return {"path": _take_snapshot(args)}


def handle_create_snapshot(args: dict) -> None:
    snapshot_id = args["snapshot_id"]
    backend     = args.get("backend", "lvm")
    try:
        path = _take_snapshot(args, args.get("server"))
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
    """Export a snapshot, convert it to qcow2 and upload it to image-api as an image of `image["project_id"]`. The snapshot
    of an encrypted volume (`image["encryption_key_id"]`) is uploaded as its LUKS container (raw), with the image's own copy
    of the key; the copy is deleted again when the upload fails."""
    raw = qcow = image_key = None
    uploaded = False
    try:
        with tempfile.NamedTemporaryFile(suffix=".raw", delete=False) as f:
            raw = f.name
        with tempfile.NamedTemporaryFile(suffix=".qcow2", delete=False) as f:
            qcow = f.name
        form = {"name": image["name"], "disk_format": "qcow2", "container_format": "bare",
                "visibility": image.get("visibility", "private"), "project_id": image["project_id"]}
        if image.get("encryption_key_id"):
            encrypted_images.export_container(snapshot_path, backend, image["encryption_key_id"], raw, _export_volume_to_file)
            image_key = key_client.copy_key(image["encryption_key_id"], image["project_id"], f"image-{image['name']}")
            form.update(disk_format="raw", encryption_key_id=image_key)
            upload, filename = raw, f"{image['name']}.raw"
        else:
            if backend == "nfs":   # a qcow2 file already
                run(["qemu-img", "convert", "-f", "qcow2", "-O", "qcow2", snapshot_path, qcow], timeout=7200)
            else:
                _export_volume_to_file(snapshot_path, backend, raw)
                run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", raw, qcow], timeout=7200)
            upload, filename = qcow, f"{image['name']}.qcow2"
        with open(upload, "rb") as fh:
            resp = requests.post(f"{_image_api_url(args)}/images", headers=internal_headers(), data=form,
                                 files={"file": (filename, fh)}, timeout=7200)
        if resp.status_code >= 400:
            raise RuntimeError(f"image upload failed: image-api answered {resp.status_code}: {resp.text[:200]}")
        uploaded = True
        log.info("Uploaded snapshot %s as image %s", snapshot_path, image["name"])
    finally:
        if image_key and not uploaded and not key_client.delete_key(image_key):
            log.warning("key copy %s of the image that was not uploaded is left in key-manager", image_key)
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


GROUP_FREEZE_MAX_SECONDS = 120   # a compute node resumes a guest the group snapshot did not resume by then
GROUP_BEGIN_TIMEOUT = 60         # seconds an NFS disk copy may take to begin while the guests are paused
GROUP_BEGIN_POLL = 0.5           # seconds between two questions about that: the guests stay paused meanwhile


def _call_ok(queue: str, method: str, args: dict, timeout: int = 60) -> dict:
    reply = _rpc.call(queue, method, args, timeout=timeout)
    if reply.get("error"):
        raise RuntimeError(reply["error"])
    return reply


def _wait_copy(queue: str, args: dict, reply: dict, *, until_begun: bool = False) -> dict:
    """Ask the compute node about the disk copy of `args` until it is done (or has begun); raise when it failed."""
    deadline = time.monotonic() + (GROUP_BEGIN_TIMEOUT if until_begun else NFS_BACKUP_TIMEOUT)
    answered = time.monotonic()
    while True:
        state = reply.get("state")
        if state == "done" or (until_begun and state == "running" and reply.get("begun")):
            return reply
        if state != "running":
            raise RuntimeError(f"the compute node could not copy the disk: {reply.get('reason') or state}")
        if time.monotonic() > deadline:
            raise RuntimeError("the compute node did not " + ("begin" if until_begun else "finish") + " the copy of the disk in time")
        time.sleep(GROUP_BEGIN_POLL if until_begun else NFS_BACKUP_POLL)
        try:
            reply = _rpc.call(queue, "disk_backup_status", args, timeout=60)
            answered = time.monotonic()
        except Exception as exc:
            if time.monotonic() - answered > NFS_BACKUP_SILENCE:
                raise
            log.warning("no answer about the copy of %s: %s", args.get("path"), exc)


def handle_create_group_snapshot(args: dict) -> None:
    """A consistent group snapshot. The guests of the group's volumes are paused, every volume is snapshotted at that moment
    (an LVM volume of another node by that node's worker, an NFS disk in use by a copy its compute node begins then; one
    copy job per guest), and the guests are resumed, whatever happened. The first failure stops the snapshots not yet
    taken; each snapshot ends available or in error, and the group snapshot follows from them."""
    members, guests = args.get("members", []), args.get("guests", [])
    log.info("Creating consistent group snapshot %s: %d volumes, %d guests", args.get("group_snapshot_id"), len(members), len(guests))
    paths: dict[str, str] = {}
    errors: dict[str, str] = {}
    copies: list[tuple[str, dict, list[dict]]] = []   # (compute queue, status args, members) of each disk job begun
    after: list[dict] = []                            # NFS files no running guest writes to: copied after the resume
    paused, failure = [], None
    try:
        for guest in guests:
            reply = _call_ok(host_queue("compute", guest.get("host")), "freeze_guest",
                             {"libvirt_domain_name": guest["libvirt_domain_name"], "max_seconds": GROUP_FREEZE_MAX_SECONDS}, timeout=30)
            if reply.get("paused"):
                paused.append(guest)
        jobs: dict[tuple, list[dict]] = {}
        for m in members:
            if m.get("backend") == "nfs":
                server = m.get("server")
                if server:
                    jobs.setdefault((server.get("host"), server["libvirt_domain_name"]), []).append(m)
                else:
                    after.append(m)
                continue
            try:
                if m.get("backend") == "lvm" and m.get("host") and m["host"] != BLOCK_STORE_HOST:
                    paths[m["snapshot_id"]] = _call_ok(host_queue("block-store", m["host"]), "take_snapshot", m, timeout=120)["path"]
                else:
                    paths[m["snapshot_id"]] = _take_snapshot(m)
            except Exception as exc:
                errors[m["snapshot_id"]] = str(exc)
                raise
        for (host, domain), group in jobs.items():
            queue = host_queue("compute", host)
            disks = [{"target_dev": m["server"].get("target_dev"), "volume_id": m["volume_id"],
                      "path": nfs.snapshot_path(_snap_lv_name(m["snapshot_id"]))} for m in group]
            reply = _call_ok(queue, "start_disk_backup", {"libvirt_domain_name": domain, "disks": disks})
            if reply.get("state") == "not-running":
                after.extend(group)
                continue
            status = {"libvirt_domain_name": domain, "path": disks[0]["path"]}
            try:
                _wait_copy(queue, status, reply, until_begun=True)
            except Exception as exc:
                for m in group:
                    errors[m["snapshot_id"]] = str(exc)
                raise
            copies.append((queue, status, group))
    except Exception as exc:
        failure = exc
        log.error("group snapshot %s stopped: %s", args.get("group_snapshot_id"), exc)
    finally:
        for guest in paused:
            try:
                _call_ok(host_queue("compute", guest.get("host")), "thaw_guest", {"libvirt_domain_name": guest["libvirt_domain_name"]}, timeout=30)
            except Exception as exc:  # best-effort: the compute node resumes it on its own after GROUP_FREEZE_MAX_SECONDS
                log.error("could not resume %s after group snapshot %s: %s", guest["libvirt_domain_name"], args.get("group_snapshot_id"), exc)

    for queue, status, group in copies:
        try:
            for m in group:
                path = nfs.snapshot_path(_snap_lv_name(m["snapshot_id"]))
                _wait_copy(queue, {**status, "path": path}, {"state": "running"})
                paths[m["snapshot_id"]] = path
        except Exception as exc:
            for m in group:
                if m["snapshot_id"] not in paths:
                    errors[m["snapshot_id"]] = str(exc)
    if failure is None:
        for m in after:
            try:
                paths[m["snapshot_id"]] = _take_snapshot(m)
            except Exception as exc:
                errors[m["snapshot_id"]] = str(exc)

    for m in members:
        sid = m["snapshot_id"]
        if sid in paths:
            conductor_update_snapshot(sid, {"status": "available", "path": paths[sid]})
        else:
            conductor_mark_snapshot_error(sid, errors.get(sid) or f"not taken: the group snapshot stopped ({failure})")



COLD_CANCELLED = "cold migration cancelled on request"
COLD_BACKENDS = ("lvm", "ceph", "nfs")


def _cancel_requested(volume_id: str) -> bool:
    """Whether block-store's record of a migrating volume says somebody asked to stop its cold move (an unreadable record: no)."""
    return bool((_volume_record(volume_id) or {}).get("migration_cancel_requested_at"))


def handle_migrate_volume(args: dict) -> None:
    """Cold migration of a detached volume to another backend (LVM, Ceph, NFS). This worker is on the node of the old LV, or of
    the new one, or any worker when neither is an LV. The copy is made under the standard name (see cold_copy), the record
    follows it, and only then is the old volume deleted. A copy that fails or is cancelled leaves the volume where it was,
    `available`, with the reason."""
    volume_id, source = args["volume_id"], args.get("backend", "lvm")
    target = (args.get("target_backend") or _target_from_host(args.get("target_host", ""))).lower()
    size_gb = int(args.get("size_gb", 1))

    def stay(error: str) -> None:
        conductor_update_volume(volume_id, {"status": "available", "error_message": error, "migration_cancel_requested_at": None})

    if target not in COLD_BACKENDS or target == source:
        stay(f"cold migration failed: the target must be a different backend (lvm, ceph or nfs), not '{target}'")
        return
    cancelled = lambda: _cancel_requested(volume_id)   # noqa: E731
    if cancelled():
        stay(COLD_CANCELLED)
        return
    log.info("Cold migration of volume %s (%d GB): %s -> %s", volume_id, size_gb, source, target)
    lv = _lv_name(volume_id)
    try:
        new_path = cold_copy.copy(source, args.get("path", ""), target, lv, size_gb, args.get("encryption_key_id"),
                                  cancelled, timeout=_copy_seconds(size_gb))
    except Cancelled:
        log.info("Cold migration of volume %s cancelled on request", volume_id)
        stay(COLD_CANCELLED)
        return
    except Exception as exc:
        log.error("Cold migration of volume %s failed: %s", volume_id, exc, exc_info=True)
        stay(f"Migration to {target} failed: {exc}")
        return
    if target == "ceph" and (args.get("max_iops") or args.get("max_throughput")):
        try:
            ceph.set_qos(lv, max_iops=args.get("max_iops"), max_throughput_mbps=args.get("max_throughput"))
        except Exception as qos_exc:
            log.warning("Ceph QoS apply failed for volume %s: %s (the volume is still usable)", volume_id, qos_exc)
    conductor_update_volume(volume_id, {
        "status": "available", "path": new_path, "backend": target, "error_message": None, "migration_cancel_requested_at": None,
        "host": BLOCK_STORE_HOST if target == "lvm" else None,   # an RBD image and a file on the NFS share have no home node
    })
    log.info("Volume %s migrated cold to %s (path=%s)", volume_id, target, new_path)
    try:   # the record points at the copy now: the old volume is not needed
        _delete_backing(source, volume_id)
    except Exception as del_exc:
        log.warning("Could not delete the old %s volume of %s: %s", source, volume_id, del_exc)


def _target_from_host(target_host: str) -> str:
    """The backend in a `service@driver#pool` host string, from a block-store API older than `target_backend`."""
    if "#" in target_host:
        return target_host.split("#")[-1]
    return target_host.split("@")[-1] if "@" in target_host else ""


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
    iSCSI, this node copies it, then the record names this node and the source is told to drop its LV. On any failure, and
    on a cancel asked for during the copy, the new LV goes and the volume stays where it was (`available`, with the reason)."""
    volume_id, source = args["volume_id"], args["source_host"]
    size_gb, lv = int(args["size_gb"]), _lv_name(volume_id)
    if _cancel_requested(volume_id):
        conductor_update_volume(volume_id, {"status": "available", "error_message": COLD_CANCELLED, "migration_cancel_requested_at": None})
        return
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
        run_cancellable(["dd", f"if={dev}", f"of={path}", "bs=4M", "conv=fsync", "status=none"],
                        cancelled=lambda: _cancel_requested(volume_id), every=cold_copy.POLL_SECONDS,
                        timeout=_copy_seconds(size_gb))
    except Exception as exc:
        error = COLD_CANCELLED if isinstance(exc, Cancelled) else (str(exc) or type(exc).__name__)
        log.error("Moving volume %s from %s failed: %s", volume_id, source, error, exc_info=not isinstance(exc, Cancelled))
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
        conductor_update_volume(volume_id, {"status": "available", "migration_cancel_requested_at": None, "error_message":
                                error if error == COLD_CANCELLED else f"move to {BLOCK_STORE_HOST} failed: {error}"})
        return
    conductor_update_volume(volume_id, {"status": "available", "host": BLOCK_STORE_HOST, "path": path, "error_message": None,
                                        "migration_cancel_requested_at": None})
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
        return nfs.restore(_lv_name(volume_id), src_file, encrypted=encrypted)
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
        if _deleted_meanwhile(backup_id, "backup"):   # that delete came before there was an object to remove
            _mc(["rm", f"cloudx/{BACKUP_BUCKET}/{object_key}"], check=False)
            return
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


def _same_node(host: str | None) -> bool:
    return bool(host) and host.split(".")[0] == BLOCK_STORE_HOST.split(".")[0]


def _replica_source(args: dict):
    """Snapshot the volume of a `replica_sync`; (the source to read, what removes the snapshot)."""
    src, volume_id = args["source"], args["volume_id"]
    snap = f"repsnap-{volume_id.replace('-', '')[:12]}-{int(time.time())}"
    name = src["path"].rsplit("/", 1)[-1]
    if src["backend"] == "lvm":
        path = lvm.snapshot(name, snap, max(1, int(args.get("size_gb") or 1) // 5))
        return replica_sync.FileSource(path), lambda: lvm.delete(snap)
    path = ceph.snapshot(name, snap)
    size = ceph.size_bytes(f"{name}@{snap}")
    return (replica_sync.CommandSource(ceph.rbd_cmd("export", f"{ceph.pool()}/{name}@{snap}", "-"), size),
            lambda: ceph.delete_snapshot(path))


def _replica(target: dict, volume_id: str):
    """The replica a sync writes: this node's own (LVM, Ceph, NFS) or the LVM of another node over TCP."""
    if target["backend"] == "lvm" and not _same_node(target.get("host")):
        if not INTERNAL_TOKEN:
            raise replication.ReplicationError("internal_token is not set: the stream to another node cannot be authenticated")
        address = _parse_replication_peers().get(target["host"], target["host"])
        return replication.RemoteReplica(socket.gethostbyname(address), REPLICATION_PORT, INTERNAL_TOKEN, volume_id)
    return replica_sync.local_replica(target["backend"], volume_id)


def handle_replica_sync(args: dict) -> None:
    """Bring the replica to a snapshot of the volume, sending only the chunks that differ (all of them with `full`)."""
    volume_id = args["volume_id"]
    drop = None
    try:
        replica = _replica(args["target"], volume_id)
        source, drop = _replica_source(args)
        sent = replica_sync.sync(source, replica, bool(args.get("full")))
        conductor_update_volume(volume_id, {"replication_status": "synced", "replication_error": None,
                                            "last_replicated_at": time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime()),
                                            "last_replication_bytes": sent})
        log.info("Replica of %s synced to %s: %d bytes sent", volume_id, args["target"], sent)
    except Exception as exc:
        log.error("Replica sync of %s failed: %s", volume_id, exc, exc_info=not isinstance(exc, replication.ReplicationError))
        conductor_update_volume(volume_id, {"replication_status": "error", "replication_error": str(exc)[:1000]})
    finally:
        if drop:
            try:
                drop()
            except Exception as exc:
                log.warning("Snapshot of the replica sync of %s not removed: %s", volume_id, exc)


def _place(location: dict) -> str:
    backend = location.get("backend") or "lvm"
    return f"the LVM of {location.get('host')}" if backend == "lvm" else backend.upper() if backend == "nfs" else "Ceph"


def handle_replica_promote(args: dict) -> None:
    """Failover: the replica becomes the volume, with the replica's backend and type. The earlier copy is left where it
    was (its node may be down); its snapshots stay there and stay usable."""
    volume_id, target, old = args["volume_id"], args["target"], args.get("old") or {}
    final = _lv_name(volume_id)
    try:
        path, aside = replica_sync.promote(target["backend"], volume_id, final, bool(args.get("rollback")))
    except Exception as exc:
        log.error("Failover of %s failed: %s", volume_id, exc, exc_info=True)
        conductor_update_volume(volume_id, {"status": "available", "replication_status": "error",
                                            "replication_error": f"failover failed: {exc}"})
        return
    try:
        _rpc.call("conductor", "keep_moved_volume", {
            "volume_id": volume_id, "backend": old.get("backend") or "lvm",
            "host": old.get("host") if (old.get("backend") or "lvm") == "lvm" else None,
            "name": final, "kept_volume": None}, timeout=60)
    except Exception as exc:
        log.warning("Failover of %s: the snapshots of the earlier copy were not pinned to it: %s", volume_id, exc)
    note = f"failed over; the earlier copy stays on {_place(old)} ({old.get('path')}): remove it when it is not needed"
    if aside:
        note += f"; an older volume of the same name on {_place(target)} was renamed {aside}"
    conductor_update_volume(volume_id, {
        "status": "available", "backend": target["backend"], "path": path, "volume_type": target.get("type"),
        "host": target.get("host") if target["backend"] == "lvm" else None,
        "replication_status": "failed-over", "replication_target": None, "replication_target_type": None,
        "replication_interval": None, "replication_next_at": None, "replication_error": note})
    log.info("Volume %s failed over to %s at %s", volume_id, _place(target), path)


def handle_replica_delete(args: dict) -> None:
    volume_id = args["volume_id"]
    backend = (args.get("target") or {}).get("backend") or "lvm"
    try:
        replica_sync.delete_replica(backend, volume_id)
        log.info("Replica of %s removed from %s", volume_id, backend)
    except Exception as exc:
        log.warning("Failed to delete the replica of %s (%s): %s", volume_id, backend, exc)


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
    "retype_volume":    retype.handle_retype_volume,
    "revert_volume":    handle_revert_volume,
    "migrate_volume":   handle_migrate_volume,
    "migrate_volume_online":   handle_migrate_volume_online,
    "finish_online_migration": handle_finish_online_migration,
    "abort_online_migration":  handle_abort_online_migration,
    "create_snapshot":  handle_create_snapshot,
    "delete_snapshot":  handle_delete_snapshot,
    "take_snapshot":    handle_take_snapshot,
    "create_group_snapshot": handle_create_group_snapshot,
    "backup_volume":    handle_backup_volume,
    "restore_backup":   handle_restore_backup,
    "delete_backup":    handle_delete_backup,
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
