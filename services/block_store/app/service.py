import requests
from fastapi import HTTPException
from shared import servers
from shared.auth_middleware import CurrentUser
from shared.catalog import CatalogError
from shared.events import about
from shared.internal import internal_headers, on_behalf_headers
from shared.refs import path_ref
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from . import clients, keys
from .config import AUTH_API_URL, LVM_HOSTS, compute_api_url, image_api_url, log
from .db import DB
from .lookups import (
    _resolve_volume_type,
    _validate_backend,
    name_taken,
    require_snapshot,
    require_volume,
    snapshot_host,
)
from shared.domain import check_domain_caps, lock_domain, visible_projects
from .models import Snapshot, Volume, VolumeBackup, VolumeQuota, new_id
from .schemas import VolumeInternalIn
from .serializers import obj_to_dict


def _check_auth_volume_quota(project_id: str, size: int, db: Session, grows: Volume | None = None):
    others = (Volume.status.not_in(["deleting", "error"]), *([Volume.id != grows.id] if grows else []))
    try:
        quota_resp = requests.get(f"{AUTH_API_URL}/internal/projects/{project_id}/quota", headers=internal_headers(), timeout=5)
        if quota_resp.status_code == 200:
            auth_quota = quota_resp.json()
            max_vol_gb = auth_quota.get("max_volume_gb", 100)
            lock_domain(db, f"block-store:{project_id}")
            current_vols = db.scalars(select(Volume).where(Volume.project_id == project_id, *others)).all()
            used_gb = sum(v.size_gb for v in current_vols)
            if used_gb + size > max_vol_gb:
                raise HTTPException(
                    status_code=413,
                    detail=f"Volume GB quota exceeded: {used_gb + size}/{max_vol_gb} GB limit reached",
                )
            check_domain_caps(db, auth_quota.get("domain"), {"max_volume_gb": (lambda ids: db.scalar(
                select(func.coalesce(func.sum(Volume.size_gb), 0)).where(
                    Volume.project_id.in_(ids), *others)), size)})
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("Auth project volume quota check skipped: %s", exc)


def check_volume_quota(db: Session, project_id: str | None, count: int, size_gb: int, grows: Volume | None = None) -> None:
    """413 when `count` more volumes of `size_gb` GB in all would pass the project's quota (auth-api's GB limit, then the
    block-store quota row when the project has one). For a volume that `grows`, `size_gb` is what it will have.
    Until the commit nobody else gets room in the project."""
    _check_auth_volume_quota(project_id, size_gb, db, grows)
    quota = db.get(VolumeQuota, project_id) if project_id else None
    if not quota:
        return
    lock_domain(db, f"block-store:{project_id}")   # also when auth-api did not answer
    current_vols = db.scalars(select(Volume).where(Volume.project_id == project_id, Volume.status.not_in(["deleting", "error"]),
                                                   *([Volume.id != grows.id] if grows else []))).all()
    if len(current_vols) + count > quota.volumes:
        raise HTTPException(status_code=413, detail=f"Volume quota exceeded: {len(current_vols)}/{quota.volumes} volumes used")
    used_gb = sum(v.size_gb for v in current_vols)
    if used_gb + size_gb > quota.gigabytes:
        raise HTTPException(status_code=413, detail=f"Volume GB quota exceeded: {used_gb + size_gb}/{quota.gigabytes} GB would be used")


def start_extend(db: Session, volume: Volume, new_size) -> dict:
    """Have the worker make a volume larger. The new size counts from now on; the worker gives the old one back when it fails."""
    refuse_while_moving(volume, "extend")
    if volume.status == "in-use":
        raise HTTPException(status_code=409, detail="cannot extend an attached volume")
    if volume.status not in ("available", "error"):
        raise HTTPException(status_code=409, detail=f"cannot extend a volume that is {volume.status}")
    old, status = volume.size_gb, volume.status
    if not isinstance(new_size, int) or isinstance(new_size, bool) or new_size <= old:
        raise HTTPException(status_code=400, detail=f"new_size must be > current size ({old} GB)")
    check_volume_quota(db, volume.project_id, 1, new_size, grows=volume)
    volume.status, volume.size_gb = "extending", new_size
    db.commit()
    try:
        clients.cast_to_worker("extend_volume", {
            "volume_id": volume.id, "name": volume.name, "path": volume.path, "backend": volume.backend,
            "new_size_gb": new_size, "old_size_gb": old,
            **({"encryption_key_id": volume.encryption_key_id} if volume.encryption_key_id else {}),
        })
    except Exception as exc:
        log.error("extend of volume %s was not sent: %s", volume.id, exc)
        volume.status, volume.size_gb = status, old
        db.commit()
        raise HTTPException(status_code=502, detail="the storage worker cannot be asked now; the volume is as it was") from exc
    db.refresh(volume)
    return obj_to_dict(volume)


def resolve_readable_image(ref: str, current: dict) -> dict:
    """The record of the image `ref` (its `id` checked), looked up as the caller: image-api answers 404 for an image
    `current` may not read.

    The internal token states who is asking (X-Caller-Claims), so the same 404 covers a missing image and one that
    belongs to somebody else. A catalog or connection failure, or image-api refusing this service, is a 502.
    """
    try:
        headers = on_behalf_headers(current)
    except ValueError as exc:  # the claims do not fit in the header: image-api would read the call as anonymous
        raise HTTPException(status_code=400, detail="caller identity cannot be sent to image-api") from exc
    try:  # quoted: a ref with / ? # must not address another image-api route
        response = requests.get(f"{image_api_url()}/images/{path_ref(ref)}", headers=headers, timeout=8)
    except (CatalogError, requests.RequestException) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if response.status_code >= 400:
        detail = clients._response_detail(response)
        if response.status_code in (401, 403) or response.status_code >= 500:  # not the caller's doing
            raise HTTPException(status_code=502, detail=f"image-api answered {response.status_code}: {detail}")
        raise HTTPException(status_code=response.status_code, detail=detail)
    try:
        image_id = response.json()["id"]
    except (ValueError, KeyError, TypeError):
        image_id = None
    if not isinstance(image_id, str) or not image_id:
        raise HTTPException(status_code=502, detail=f"image-api answered an image without an id for '{ref}'")
    return response.json()


def lvm_hosts() -> list[str]:
    """The configured LVM storage nodes (BLOCK_STORE_LVM_HOSTS)."""
    return list(LVM_HOSTS)


def pick_lvm_host(db: Session, hosts: list[str] | None = None) -> str | None:
    """Storage node with the least allocated GB among the configured LVM hosts (None if none are configured)."""
    hosts = LVM_HOSTS if hosts is None else hosts
    if not hosts:
        return None
    used = dict(db.execute(
        select(Volume.host, func.coalesce(func.sum(Volume.size_gb), 0))
        .where(Volume.host.in_(hosts), Volume.status != "deleting")
        .group_by(Volume.host)
    ).all())
    return min(hosts, key=lambda h: used.get(h, 0))  # min() keeps the first host on ties


def _create_volume_record(
    db: Session, payload: VolumeInternalIn, project_id: str | None = None, multiattach: bool = False,
    current: dict | None = None, group=None,
) -> dict:
    """`group`: the VolumeGroup the new volume goes into (the caller checked that it may use it)."""
    if name_taken(db, Volume, payload.name, project_id):   # names are unique per project
        raise HTTPException(status_code=409, detail="volume already exists")

    image_ref = payload.image_ref or payload.image_id or getattr(payload, "image", None)
    snapshot_ref = payload.snapshot_id or getattr(payload, "snapshot", None)
    source_vol_ref = payload.source_volume_id or getattr(payload, "source_volume", None)

    source_count = sum(bool(x) for x in (
        image_ref,
        snapshot_ref,
        source_vol_ref,
    ))
    if source_count > 1:
        raise HTTPException(status_code=400, detail="choose only one source: image, snapshot, or source_volume")

    vt = _resolve_volume_type(db, payload.volume_type)
    _validate_backend(vt)
    if group is not None:
        from .groups import refuse_type_outside
        refuse_type_outside(group, vt.name)
    backend = vt.backend
    host = None  # storage node (LVM only); clones and snapshot restores must stay on the source's node

    volume_id = new_id()
    source_type = payload.source_type
    bootable    = payload.bootable
    snapshot_id = None
    source_volume_id = None
    snapshot_path = source_path = None  # device paths the worker copies from
    image_url = None  # resolved before the record exists, so a catalog failure leaves nothing behind
    key_id = None  # key-manager secret of an encrypted volume; a clone or restore reuses the key of its source
    image_key = payload.image_encryption_key_id if image_ref else None  # an encrypted image's key: the volume gets a copy

    # Validate sources exist before creating record
    if image_ref:
        source_type = "image"
        bootable = True
        try:
            image_url = image_api_url()
        except CatalogError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    elif snapshot_ref:
        snap = require_snapshot(db, snapshot_ref, current)
        if snap.status != "available" or not snap.path:
            raise HTTPException(status_code=409, detail=f"snapshot is not available (status={snap.status})")
        if payload.size_gb < snap.size_gb:
            raise HTTPException(status_code=400, detail=f"size_gb must be >= snapshot size ({snap.size_gb} GB)")
        snapshot_id = snap.id
        snapshot_path = snap.path
        source_type = "snapshot"
        backend = snap.backend or backend
        snap_volume = db.get(Volume, snap.volume_id)
        host = snapshot_host(snap, snap_volume)
        # group snapshots did not record the key of their volume
        key_id = snap.encryption_key_id or (snap_volume.encryption_key_id if snap_volume else None)
    elif source_vol_ref:
        src = require_volume(db, source_vol_ref, current)
        if src.status != "available" or not src.path:
            raise HTTPException(status_code=409, detail=f"source volume must be available to clone (status={src.status})")
        if payload.size_gb < src.size_gb:
            raise HTTPException(status_code=400, detail=f"size_gb must be >= source volume size ({src.size_gb} GB)")
        source_volume_id = src.id
        source_path = src.path
        source_type = "volume"
        bootable = src.bootable
        backend = src.backend or backend
        host = src.host
        key_id = src.encryption_key_id
    else:
        source_type = source_type or "blank"

    if payload.encrypted and (snapshot_ref or source_vol_ref) and not key_id:
        raise HTTPException(status_code=400, detail="the source is not encrypted: an encrypted volume cannot be a copy of a plain one")

    if backend == "lvm" and not (snapshot_ref or source_vol_ref):
        host = pick_lvm_host(db)

    new_key = False
    if image_key:  # the image's LUKS container is copied as it is: the volume needs the same passphrase, in its own key
        key_id = keys.copy(image_key, project_id, f"volume-{payload.name}")
        new_key = True
    elif payload.encrypted and not key_id:  # asked before anything exists, so a key-manager failure leaves nothing behind
        key_id = keys.create(project_id, f"volume-{payload.name}")
        new_key = True

    # what is in it: nothing, what its source has, or what somebody put into an image
    content = {}
    if snapshot_ref:   # maybe taken before there was a filesystem: the node looks
        content = {"used_by": snap_volume.used_by if snap_volume else "server"}
    elif source_vol_ref:
        content = {"used_by": src.used_by, "filesystem": src.filesystem}
    elif image_ref:
        content = {"used_by": "server"}

    # Create DB record immediately with status='creating'
    volume = Volume(
        id=volume_id,
        name=payload.name,
        size_gb=payload.size_gb,
        status="creating",
        path="",                          # worker fills this in
        backend=backend,
        host=host,
        bootable=bootable,
        image_id=image_ref or None,
        snapshot_id=snapshot_id,
        source_volume_id=source_volume_id,
        source_type=source_type,
        volume_type=vt.name,
        project_id=project_id,
        multiattach=multiattach,
        encryption_key_id=key_id,
        group_id=group.id if group is not None else None,
        **content,
    )
    db.add(volume)
    db.commit()
    db.refresh(volume)

    # Cast to worker for actual storage creation
    message = {
        "volume_id":       volume_id,
        "name":            payload.name,
        "size_gb":         payload.size_gb,
        "backend":         backend,
        "image_ref":       image_ref,
        "snapshot_id":     snapshot_id,
        "source_volume_id": source_volume_id,
        "snapshot_path":   snapshot_path,
        "source_path":     source_path,
        "bootable":        bootable,
        "lvm_type":        getattr(vt, "lvm_type", "default"),
        "max_iops":        getattr(vt, "max_iops", None),       # Ceph QoS: IOPS limit
        "max_throughput":  getattr(vt, "max_throughput", None), # Ceph QoS: MB/s limit
        "_image_api_url":  image_url,
    }
    if key_id:
        message["encryption_key_id"] = key_id  # the id only: the worker reads the passphrase from key-manager itself
    if image_key:
        message["image_encrypted"] = True   # copy the container, never write the image through a new LUKS layer
    if image_ref and getattr(payload, "trusted_image_certificates", None):
        message["trusted_image_certificates"] = list(payload.trusted_image_certificates)   # the root volume of a server
    try:
        clients.cast_to_worker("create_volume", message)
    except Exception:
        if new_key:  # nothing will ever use the key
            db.delete(volume)
            db.commit()
            keys.delete(key_id)
        raise
    try:
        clients._rpc.publish_event("volume.create.start", {
            "volume_id":  volume_id,
            "name":       payload.name,
            "size_gb":    payload.size_gb,
            "status":     "creating",
            **about(project_id, current),
        })
    except Exception as exc:
        log.warning("volume.create.start event not published: %s", exc)

    return obj_to_dict(volume)


def _list_volumes_query(current: CurrentUser, db: DB):
    q = select(Volume)
    ids = visible_projects(current)
    if ids is not None:
        q = q.where(Volume.project_id.in_(ids))
    return q


def _reconcile_orphan_volumes(db: DB):
    """Mark volumes as available if their attached server no longer exists.

    The volumes are read before the servers, and only change when they are still with the same server: one that is
    attached to a new server meanwhile is left alone.
    """
    held = db.execute(select(Volume.id, Volume.attached_to_server_id).where(
        Volume.status == "in-use", Volume.attached_to_server_id.is_not(None))).all()
    if not held:
        return
    try:
        existing = {s["id"] for s in servers.all_servers(compute_api_url(), timeout=5)}
        for volume_id, server_id in held:
            if server_id not in existing:
                db.execute(update(Volume).where(Volume.id == volume_id, Volume.status == "in-use", Volume.attached_to_server_id == server_id)
                           .values(attached_to_server_id=None, target_device=None, status="available"))
                log.warning("volume %s is available again: its server %s no longer exists", volume_id, server_id)
        db.commit()
    except Exception as exc:
        log.warning("orphan volume reconcile failed: %s", exc)
        db.rollback()


def refuse_while_moving(volume: Volume, action: str) -> None:
    """A `migrating` volume is being copied to another backend or node, and the copy ends by deleting one of the two:
    attaching, extending or deleting it meanwhile would act on the copy that goes (os-force_delete and os-reset_status
    stay for an admin when a move is stuck)."""
    if volume.status == "migrating":
        raise HTTPException(status_code=409, detail=f"volume '{volume.name or volume.id}' is migrating; {action} it when that is done")


def refuse_if_snapshots(db: Session, volume: Volume) -> None:
    """Ceph cannot remove a volume that has snapshots, and the row would be gone, leaving the image behind; LVM removes the
    snapshots with it."""
    if db.scalar(select(Snapshot.id).where(Snapshot.volume_id == volume.id).limit(1)):
        raise HTTPException(status_code=409, detail="volume has snapshots, delete them first")
    refuse_during_backup(db, volume)


def refuse_during_backup(db: Session, volume: Volume) -> None:
    """A backup reads a snapshot it made of the volume, which goes when the backup is done."""
    if reason := running_backup(db, volume):
        raise HTTPException(status_code=409, detail=reason)


def running_backup(db: Session, volume: Volume) -> str | None:
    name = db.scalar(select(VolumeBackup.name).where(VolumeBackup.volume_id == volume.id, VolumeBackup.status == "creating").limit(1))
    return f"backup '{name}' of the volume is being made; wait for it, or delete it" if name is not None else None


def refuse_if_migrating(volume: Volume) -> None:
    """A migration deletes the old volume when it is done, and `lvremove` takes an LV's snapshots with it."""
    if volume.status == "migrating":
        raise HTTPException(status_code=409, detail=f"volume '{volume.name or volume.id}' is migrating; snapshot it when that is done")


def start_snapshot_delete(db: Session, snapshot: Snapshot) -> None:
    """Mark the snapshot `deleting` and have the worker remove it, unless another block-store-api instance just did."""
    seen = snapshot.status
    message = {"snapshot_id": snapshot.id, "name": snapshot.name, "path": snapshot.path, "backend": snapshot.backend,
               **({"kept_volume": snapshot.kept_volume} if snapshot.kept_volume else {}),
               **({"host": snapshot.host} if snapshot.host else {})}
    marked = db.execute(update(Snapshot).where(Snapshot.id == snapshot.id, Snapshot.status == seen).values(status="deleting")
                        .execution_options(synchronize_session=False)).rowcount == 1
    db.commit()
    if marked:
        clients.cast_to_worker("delete_snapshot", message)


def start_volume_delete(db: Session, volume: Volume) -> None:
    """Mark the volume `deleting` (it leaves its group), have its worker remove it and drop its key unless a clone,
    snapshot or backup still needs it. The caller checked that it may go."""
    from .replicas import ACTIVE, delete_replica
    if volume.replication_status in ACTIVE:   # the replica goes with the volume
        delete_replica(db, volume)
    volume.status = "deleting"
    volume.group_id = None
    db.commit()
    # Cast to worker for backend cleanup, then conductor will delete the record
    clients.cast_to_worker("delete_volume", {
        "volume_id": volume.id,
        "name":      volume.name,
        "path":      volume.path,
        "backend":   volume.backend,
    })
    keys.release(db, volume.encryption_key_id, volume_id=volume.id)


def snapshot_server(volume: Volume) -> dict | None:
    """The guest that may be writing to an NFS volume, for the worker that snapshots it: its node has to make the copy while
    it runs. None for a volume no server uses, and for LVM and Ceph, which snapshot a volume in use themselves."""
    if volume.backend != "nfs" or not volume.attached_to_server_id:
        return None
    if volume.multiattach:
        raise HTTPException(status_code=409, detail="a multi-attach NFS volume cannot be snapshotted while it is attached: "
                                                    "several servers may write to it")
    server = clients.server_placement(volume.attached_to_server_id)
    if not server or not server.get("host") or not server.get("libvirt_domain_name"):
        return None
    root = server.get("root_volume_id") == volume.id
    return {"host": None if server["host"] == clients.LEGACY_COMPUTE_HOST else server["host"],
            "libvirt_domain_name": server["libvirt_domain_name"], "volume_id": volume.id,
            "target_dev": "sda" if root else volume.target_device}   # no device recorded: the compute worker finds it


def _do_create_snapshot(db: Session, volume_id: str, snap_name: str, upload_image: dict | None = None,
                        schedule_id: str | None = None, group_snapshot_id: str | None = None) -> dict:
    """A snapshot of the volume `volume_id` (an id: the caller resolved and checked the volume)."""
    snap, message = snapshot_record(db, volume_id, snap_name, schedule_id=schedule_id, group_snapshot_id=group_snapshot_id)
    if upload_image:  # the worker uploads the snapshot as an image, then drops it
        message["_upload_image"] = upload_image
    clients.cast_to_worker("create_snapshot", message)
    return obj_to_dict(snap)


def snapshot_record(db: Session, volume_id: str, snap_name: str, schedule_id: str | None = None,
                    group_snapshot_id: str | None = None) -> tuple[Snapshot, dict]:
    """The `creating` row of a snapshot of the volume `volume_id`, and the `create_snapshot` message that makes it."""
    source = db.get(Volume, volume_id)
    if source is None:
        raise HTTPException(status_code=404, detail=f"volume '{volume_id}' not found")
    if name_taken(db, Snapshot, snap_name, source.project_id):   # unique in the volume's project
        raise HTTPException(status_code=409, detail="snapshot already exists")
    refuse_if_migrating(source)
    server = snapshot_server(source)

    snapshot_id = new_id()
    import math
    cow_gb = max(1, math.ceil(source.size_gb * 0.2))

    # Create record with status='creating'
    snap = Snapshot(
        id=snapshot_id,
        name=snap_name,
        volume_id=source.id,
        project_id=source.project_id,
        size_gb=source.size_gb,
        status="creating",
        path="",
        backend=source.backend,
        encryption_key_id=source.encryption_key_id,
        schedule_id=schedule_id,
        group_snapshot_id=group_snapshot_id,
    )
    db.add(snap)
    db.commit()
    db.refresh(snap)

    message = {
        "snapshot_id":  snapshot_id,
        "name":         snap_name,
        "volume_id":    source.id,
        "volume_path":  source.path,
        "backend":      source.backend,
        "cow_gb":       cow_gb,
    }
    if source.encryption_key_id:
        message["encrypted"] = True
    if server:
        message["server"] = server
    return snap, message
