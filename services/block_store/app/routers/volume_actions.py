from datetime import datetime

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from shared import policy
from shared.auth_middleware import CurrentUser, InternalAuth
from sqlalchemy import select

from .. import clients, keys
from ..config import STORAGE_NFS_DRIVER, log
from ..db import DB
from ..groups import refuse_type_outside
from ..lookups import _resolve_volume_type, require_snapshot, require_volume, volume_qos
from ..models import Snapshot, Volume, VolumeGroup
from ..service import lvm_hosts, pick_lvm_host, refuse_if_snapshots, refuse_while_moving, running_backup
from ..schemas import RetypedIn
from ..serializers import obj_to_dict

router = APIRouter()


def _target_backend(target_host: str, data: dict) -> str:
    """The backend named in the body, or the one in a `service@driver#pool` host string (the pool, else the driver), lower case."""
    if data.get("backend"):
        return str(data["backend"]).lower()
    if "#" in target_host:
        return target_host.split("#")[-1].lower()
    if "@" in target_host:
        return target_host.split("@")[-1].lower()
    return ""


ONLINE_BACKENDS = ("lvm", "ceph", "nfs")


def _node_move_refusal(volume, node: str, target: str, online: bool = False) -> str | None:
    """Why the volume cannot move to the LVM of `node`, or None. Online (the guest's disk is mirrored) the source may also be
    a Ceph image or an NFS file; the cold copies pull an LV from its node over iSCSI, so they need an LVM source."""
    sources = ONLINE_BACKENDS if online else ("lvm",)
    if volume.backend not in sources or target != "lvm":
        kind = "an LVM, Ceph or NFS volume" if online else "an LVM volume"
        return f"naming a node moves {kind} to the LVM of that node; leave `node` out to change the backend"
    if volume.backend == "lvm" and not volume.host:
        return "the volume has no storage node recorded"
    if volume.backend == "lvm" and volume.host == node:
        return f"the volume is already on {node}"
    if node not in lvm_hosts():
        return f"'{node}' is not an LVM storage node (BLOCK_STORE_LVM_HOSTS)"
    return None


def _lvm_node_for(db, server: dict) -> str | None:
    """Where a new LV for a server's disk goes: the server's own compute node when it is an LVM storage node (the disk is
    then local, no iSCSI), else the storage node block-store picks for a new volume."""
    own = (server.get("host") or "").split(".")[0]
    for host in lvm_hosts():
        if own and host.split(".")[0] == own:
            return host
    return pick_lvm_host(db)


def _migrate_attached(db, volume, current: dict, target_host: str, target: str, node: str | None = None):
    """Move a volume of a running server without stopping it, root disks included: to another backend (LVM, Ceph, NFS) or to
    the LVM of a named storage node (`node`, admin): block-store's worker makes the new volume, the compute worker of the
    server's node mirrors the disk to it and pivots (libvirt blockCopy)."""
    if node and current.get("role") != "admin":
        raise HTTPException(status_code=403, detail="only an admin may choose the storage node of a volume")
    reason = None
    if not volume.attached_to_server_id:
        reason = "the volume is in-use but attached to no server; reset its status first"
    elif volume.multiattach:
        reason = "a multi-attach volume cannot be migrated online"
    elif (volume.replication_status or "disabled") != "disabled":
        reason = "a volume with replication cannot be migrated online; disable replication first"
    elif volume.backend not in ONLINE_BACKENDS:
        reason = f"online migration supports LVM, Ceph and NFS volumes, this one is {volume.backend}"
    elif node and (refusal := _node_move_refusal(volume, node, target, online=True)):
        reason = refusal
    elif not node and (target not in ONLINE_BACKENDS or target == volume.backend):
        reason = f"the target must be a different backend (lvm, ceph or nfs), not '{target or target_host}'"
    elif target == "nfs" and not STORAGE_NFS_DRIVER:
        reason = "NFS driver is disabled (STORAGE_NFS_DRIVER=false)"
    elif busy := db.scalar(select(Snapshot).where(Snapshot.volume_id == volume.id, Snapshot.status.in_(("creating", "deleting"))).limit(1)):
        reason = f"snapshot '{busy.name}' of the volume is {busy.status}; migrate the volume when that is done"
    else:
        reason = running_backup(db, volume)
    if reason:
        raise HTTPException(status_code=409, detail=reason)

    server = clients.server_placement(volume.attached_to_server_id)
    if not server:
        raise HTTPException(status_code=404, detail=f"server '{volume.attached_to_server_id}' not found")
    root = server.get("root_volume_id") == volume.id
    if server.get("status") != "ACTIVE":
        raise HTTPException(status_code=409, detail=f"the server must be ACTIVE for an online migration (it is {server.get('status')}); detach the volume to move it cold")
    if current.get("role") != "admin" and server.get("locked"):
        raise HTTPException(status_code=409, detail="server is locked; unlock it first")
    if not server.get("host") or not server.get("libvirt_domain_name"):
        raise HTTPException(status_code=409, detail="the server has no compute host or libvirt domain recorded")

    volume.status = "migrating"   # still attached; not in-use, so detach, delete and extend refuse until the workers are done
    db.commit()
    # "host" routes the message: to the storage node that will own a new LV, else to the one that owns the old LV
    route = node or (_lvm_node_for(db, server) if target == "lvm" else volume.host)
    clients.cast_to_worker("migrate_volume_online", {
        "volume_id": volume.id, "backend": volume.backend, "path": volume.path, "host": route, "source_host": volume.host,
        "size_gb": volume.size_gb,
        "target_backend": target, "node": node, "root": root,
        "target_dev": "sda" if root else volume.target_device,   # the domain's root disk is sda
        "id": volume.attached_to_server_id, "libvirt_domain_name": server["libvirt_domain_name"],
        "compute_host": None if server["host"] == clients.LEGACY_COMPUTE_HOST else server["host"],
        **({"encryption_key_id": volume.encryption_key_id} if volume.encryption_key_id else {}),
        **{k: v for k, v in volume_qos(db, volume).items() if v},
    })
    log.info("Online volume migration dispatched: %s (%s) → %s", volume.id, volume.backend, target)
    return {"migration_status": "migrating", "online": True, "volume_id": volume.id, "target_backend": target}


def _cancel_move(db, volume):
    """Stop a migration. Online (the volume is attached to a running server): the compute worker of the server's node stops the
    copy before its pivot, and the workers put the record back (`in-use`, the new volume deleted). Cold (a detached volume, to
    another backend or node): the request is noted on the record, and the worker that copies reads it every few seconds, stops,
    removes its half-made copy and leaves the volume `available` where it was. A copy that has finished already is kept."""
    if volume.status != "migrating":
        raise HTTPException(status_code=409, detail=f"the volume is not migrating (it is {volume.status})")
    if not volume.attached_to_server_id:
        volume.migration_cancel_requested_at = datetime.utcnow()
        db.commit()
        log.info("Cancel of the cold migration of %s noted for its worker", volume.id)
        return JSONResponse(status_code=202, content={"cancel": "requested", "volume_id": volume.id, "online": False})
    server = clients.server_placement(volume.attached_to_server_id)
    if not server or not server.get("host"):
        raise HTTPException(status_code=409, detail="the server of the volume has no compute host recorded")
    clients.cast_to_compute(server["host"], "cancel_volume_migration", {"volume_id": volume.id, "id": server["id"]})
    log.info("Cancel of the online migration of %s sent to %s", volume.id, server["host"])
    return JSONResponse(status_code=202, content={"cancel": "requested", "volume_id": volume.id, "online": True})


def _cold_move_refusal(db, volume, node: str, server_id: str | None = None) -> str | None:
    """Why the volume cannot be copied cold to the LVM of `node`, or None. It must be `available`, or (with `server_id`)
    still attached to that server, which is about to release it."""
    reason = _node_move_refusal(volume, node, "lvm")
    if reason:
        return reason
    if volume.status == "migrating":
        return "the volume is migrating already"
    if server_id and volume.status == "in-use":
        if volume.attached_to_server_id != server_id:
            return f"the volume is attached to server {volume.attached_to_server_id}, not {server_id}"
    elif volume.status != "available":
        return f"the volume must be available or attached to a running server to move to another node (it is {volume.status})"
    if volume.multiattach:
        return "a multi-attach volume cannot be moved to another node"
    if (volume.replication_status or "disabled") != "disabled":
        return "a volume with replication cannot be moved to another node; disable replication first"
    if db.scalar(select(Snapshot.id).where(Snapshot.volume_id == volume.id).limit(1)):
        return "a volume with snapshots cannot be moved to another node: its snapshots stay on the old node's LVM"
    return running_backup(db, volume)


def _start_cold_move(db, volume, node: str) -> None:
    """The target node's worker pulls the volume from its node over iSCSI; the volume is `migrating` meanwhile, so nothing
    attaches or deletes it."""
    volume.status, volume.migration_cancel_requested_at = "migrating", None
    db.commit()
    clients.cast_to_worker("move_volume_to_node", {"host": node, "volume_id": volume.id, "size_gb": volume.size_gb,
                                                   "source_host": volume.host})
    log.info("Volume move to another node dispatched: %s %s -> %s", volume.id, volume.host, node)


def _move_detached(db, volume, current: dict, target: str, node: str):
    """Copy a detached LVM volume to the LVM of another storage node (admin)."""
    if current.get("role") != "admin":
        raise HTTPException(status_code=403, detail="only an admin may choose the storage node of a volume")
    reason = _node_move_refusal(volume, node, target) or _cold_move_refusal(db, volume, node)
    if reason:
        raise HTTPException(status_code=409, detail=reason)
    _start_cold_move(db, volume, node)
    return {"migration_status": "migrating", "online": False, "volume_id": volume.id, "node": node}


def _migrate_detached(db, volume, target_host: str, target: str):
    """Copy a detached volume to another backend (LVM, Ceph, NFS) and delete the old one: the cold migration. The worker on the
    old LV's node copies from LVM, the one on a node block-store picks copies to LVM, any worker copies between Ceph and NFS."""
    if target not in ONLINE_BACKENDS or target == volume.backend:
        reason = f"the target must be a different backend (lvm, ceph or nfs), not '{target or target_host}'; name a node to move an LVM volume to another node"
    elif target == "nfs" and not STORAGE_NFS_DRIVER:
        reason = "NFS driver is disabled (STORAGE_NFS_DRIVER=false)"
    elif volume.multiattach:
        reason = "a multi-attach volume cannot be migrated"
    elif (volume.replication_status or "disabled") != "disabled":
        reason = "a volume with replication cannot be migrated; disable replication first"
    elif db.scalar(select(Snapshot.id).where(Snapshot.volume_id == volume.id).limit(1)):
        reason = ("a volume with snapshots moves only while it is attached to a running server: the cold migration deletes the "
                  "old volume they depend on")
    else:
        reason = running_backup(db, volume)
    if reason:
        raise HTTPException(status_code=409, detail=reason)
    volume.status, volume.migration_cancel_requested_at = "migrating", None
    db.commit()
    # a new LV is made on the storage node block-store picks (a Ceph or NFS volume has no home node to fall back on); without
    # `host` the message goes to the node of the old LV, or to any worker
    route = {"host": pick_lvm_host(db)} if target == "lvm" else {}
    clients.cast_to_worker("migrate_volume", {
        **route,
        "volume_id": volume.id, "name": volume.name, "path": volume.path, "backend": volume.backend, "size_gb": volume.size_gb,
        "target_host": target_host, "target_backend": target,
        **({"encryption_key_id": volume.encryption_key_id} if volume.encryption_key_id else {}),
        **{k: v for k, v in volume_qos(db, volume).items() if v},
    })
    log.info("Cold volume migration dispatched: %s (%s) -> %s", volume.id, volume.backend, target)
    return {"migration_status": "migrating", "online": False, "volume_id": volume.id, "target_host": target_host,
            "target_backend": target}


def _retype_encryption(db, volume, vt, encrypt: bool) -> dict:
    """Encrypt or decrypt a volume while it changes type: the worker copies it into a new volume (through the LUKS layer on
    one side) and puts that in its place. Only a detached volume without snapshots: a guest would keep writing to the old
    one, and LVM snapshots belong to the old LV. A new key is made before anything else, so a key-manager failure leaves
    the volume as it is."""
    if volume.status != "available" or volume.attached_to_server_id:
        raise HTTPException(status_code=409, detail=f"detach the volume to change its encryption (status={volume.status})")
    refuse_if_snapshots(db, volume)
    new_key = keys.create(volume.project_id, f"volume-{volume.name}") if encrypt else None
    volume.status, volume.error_message = "retyping", None
    db.commit()
    message = {"volume_id": volume.id, "backend": volume.backend, "path": volume.path, "size_gb": volume.size_gb,
               "host": volume.host, "new_type": vt.name, "lvm_type": vt.lvm_type or "default",
               "max_iops": vt.max_iops, "max_throughput": vt.max_throughput,
               "old_key_id": volume.encryption_key_id, "new_key_id": new_key}
    try:
        clients.cast_to_worker("retype_volume", message)
    except Exception:
        volume.status = "available"
        db.commit()
        if new_key:
            keys.delete(new_key)
        raise
    log.info("Retype of volume %s to %s: %s", volume.id, vt.name, "encrypting" if encrypt else "decrypting")
    return obj_to_dict(volume)


@router.post("/internal/volumes/{ref}/retyped", dependencies=[InternalAuth])
def volume_retyped(ref: str, payload: RetypedIn, db: DB):
    """The worker's report on a retype that changed the encryption. Success: the volume takes the new key and type and the
    old key goes unless a backup still needs it. Failure: the volume stays as it was and the new key goes."""
    volume = db.get(Volume, ref)
    if volume is None:
        raise HTTPException(status_code=404, detail=f"volume '{ref}' not found")
    if volume.status != "retyping":
        raise HTTPException(status_code=409, detail=f"volume '{ref}' is not being retyped (status={volume.status})")
    if payload.ok:
        old_key = volume.encryption_key_id
        volume.encryption_key_id, volume.volume_type = payload.new_key_id, payload.new_type
        volume.path = payload.path or volume.path
        volume.status, volume.error_message = "available", None
        db.commit()
        keys.release(db, old_key, volume_id=volume.id)
    else:
        volume.status = "available" if payload.intact else "error"
        volume.error_message = f"retype failed: {payload.error or 'unknown error'}"
        db.commit()
        keys.release(db, payload.new_key_id, volume_id=volume.id)
    return obj_to_dict(volume)


@router.post("/internal/volumes/{ref}/move-to-node", dependencies=[InternalAuth])
def move_to_node_internal(ref: str, payload: dict, db: DB):
    """A stopped server's volume goes with the server to `node` (cold migration with move_volumes): compute-api asks with
    `dry_run` before the migration starts, the source compute worker asks for real once the server has released it."""
    volume = require_volume(db, ref)
    node, server_id, dry_run = payload.get("node"), payload.get("server_id"), bool(payload.get("dry_run"))
    if not node:
        raise HTTPException(status_code=400, detail="node is required")
    reason = _cold_move_refusal(db, volume, node, server_id)
    if not reason and not dry_run and volume.status != "available":
        reason = f"the volume is {volume.status}; it moves once the server has released it"
    if reason:
        raise HTTPException(status_code=409, detail=reason)
    if not dry_run:
        _start_cold_move(db, volume, node)
    return {"volume_id": volume.id, "node": node, "dry_run": dry_run}


def _bootable_flag(value) -> bool:
    """true/false, or the strings Cinder takes for them; anything else is 400."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    raise HTTPException(status_code=400, detail="os-set_bootable needs 'bootable': true or false")


@router.post("/volumes/{ref}/action")
def volume_action(ref: str, payload: dict, current: CurrentUser, db: DB):
    """
    Perform an action on a volume. Supported actions:

    - os-migrate_volume: Migrate a volume to a different backend/host.
      Payload: {"os-migrate_volume": {"host": "...", "force_host_copy": false}}
      With "node" (admin): the LVM of that storage node takes the volume (attached LVM or Ceph, detached LVM).

    - os-migrate_volume_cancel: Stop a migration before its copy is done (the volume stays where it was).
      Payload: {"os-migrate_volume_cancel": {}}. Answers 202; the volume is `in-use` (online) or `available` (cold) again once
      the copy has stopped.

    - os-force_delete: Admin force-delete a volume regardless of state (not one with snapshots).
      Payload: {"os-force_delete": {}}

    - os-reset_status: Reset volume status (admin only).
      Payload: {"os-reset_status": {"status": "available"}}

    - os-extend_volume: Extend volume size.
      Payload: {"os-extend_volume": {"new_size": 20}}

    - os-set_bootable: Mark the volume bootable or not (the owner).
      Payload: {"os-set_bootable": {"bootable": true}}
    """
    volume = require_volume(db, ref, current)

    # ── os-migrate_volume ──────────────────────────────────────────────────
    if "os-migrate_volume" in payload:
        data = payload["os-migrate_volume"]
        target_host = data.get("host")
        if not target_host:
            raise HTTPException(status_code=400, detail="'host' is required in os-migrate_volume")
        backend = _target_backend(target_host, data)
        node = data.get("node")
        if volume.status == "in-use":
            return _migrate_attached(db, volume, current, target_host, backend, node)
        if node:
            return _move_detached(db, volume, current, backend, node)
        # Validate state — a volume that is not attached is moved cold; an attached one goes through _migrate_attached
        if volume.status not in ("available",):
            raise HTTPException(
                status_code=409,
                detail=f"Volume must be in 'available' state to migrate (current: {volume.status})"
            )
        return _migrate_detached(db, volume, target_host, backend)

    # ── os-migrate_volume_cancel ───────────────────────────────────────────
    if "os-migrate_volume_cancel" in payload:
        return _cancel_move(db, volume)

    # ── os-force_delete ────────────────────────────────────────────────────
    elif "os-force_delete" in payload:
        policy.check("block-store:volume:force-delete", current)
        refuse_if_snapshots(db, volume)
        volume.status = "deleting"
        db.commit()
        clients.cast_to_worker("delete_volume", {
            "volume_id": volume.id,
            "name":      volume.name,
            "path":      volume.path,
            "backend":   volume.backend,
        })
        return {"status": "deleting", "id": volume.id}

    # ── os-reset_status ────────────────────────────────────────────────────
    elif "os-reset_status" in payload:
        policy.check("block-store:volume:reset-status", current)
        new_status = payload["os-reset_status"].get("status", "available")
        valid_statuses = {"available", "in-use", "error", "creating", "deleting", "extending"}
        if new_status not in valid_statuses:
            raise HTTPException(status_code=400, detail=f"Invalid status. Must be one of: {valid_statuses}")
        volume.status = new_status
        db.commit()
        return obj_to_dict(volume)

    # ── os-extend_volume ───────────────────────────────────────────────────
    elif "os-extend_volume" in payload:
        new_size = payload["os-extend_volume"].get("new_size")
        if not new_size or new_size <= volume.size_gb:
            raise HTTPException(status_code=400, detail=f"new_size must be > current size ({volume.size_gb} GB)")
        refuse_while_moving(volume, "extend")
        if volume.status == "in-use":
            raise HTTPException(status_code=409, detail="cannot extend an attached volume")
        volume.status = "extending"
        db.commit()
        clients.cast_to_worker("extend_volume", {
            "volume_id":   volume.id,
            "name":        volume.name,
            "path":        volume.path,
            "backend":     volume.backend,
            "new_size_gb": new_size,
            **({"encryption_key_id": volume.encryption_key_id} if volume.encryption_key_id else {}),
        })
        db.refresh(volume)
        return obj_to_dict(volume)

    # ── revert (to the latest snapshot, like Cinder) ───────────────────────
    elif "revert" in payload:
        snap = require_snapshot(db, payload["revert"].get("snapshot_id") or "", current)
        if snap.volume_id != volume.id:
            raise HTTPException(status_code=400, detail="snapshot does not belong to this volume")
        if volume.status != "available" or snap.status != "available":
            raise HTTPException(status_code=409, detail="volume and snapshot must be 'available'")
        if volume.backend != "lvm":
            raise HTTPException(status_code=400, detail="revert is only supported on the lvm backend")
        if snap.kept_volume or snap.host or (snap.backend or "lvm") != "lvm":
            raise HTTPException(status_code=409, detail="the volume has moved since the snapshot was taken; restore it to a new volume")
        newest = db.scalar(select(Snapshot).where(Snapshot.volume_id == volume.id).order_by(Snapshot.created_at.desc()))
        if newest.id != snap.id:
            raise HTTPException(status_code=409, detail="can only revert to the most recent snapshot")
        volume.status = "reverting"
        db.commit()
        clients.cast_to_worker("revert_volume", {
            "volume_id": volume.id, "volume_path": volume.path, "snapshot_path": snap.path,
        })
        return {"status": "reverting", "id": volume.id, "snapshot_id": snap.id}

    # ── os-set_bootable ────────────────────────────────────────────────────
    elif "os-set_bootable" in payload:
        flag = _bootable_flag((payload["os-set_bootable"] or {}).get("bootable"))
        if volume.status not in ("available", "in-use"):
            raise HTTPException(status_code=409, detail=f"cannot change bootable of a volume in '{volume.status}'")
        volume.bootable = flag
        db.commit()
        return obj_to_dict(volume)

    # ── os-retype ──────────────────────────────────────────────────────────
    elif "os-retype" in payload:
        data = payload["os-retype"]
        if volume.status not in ("available", "in-use"):
            raise HTTPException(status_code=409, detail=f"cannot retype a volume in '{volume.status}'")
        vt = _resolve_volume_type(db, data.get("new_type"))
        if volume.group_id and (group := db.get(VolumeGroup, volume.group_id)):
            refuse_type_outside(group, vt.name)
        if vt.backend != volume.backend:
            # ponytail: no data copy; a backend change needs os-migrate_volume first.
            raise HTTPException(status_code=409, detail=f"type '{vt.name}' uses backend '{vt.backend}', volume is on '{volume.backend}'")
        encrypted = data.get("encrypted")
        if encrypted is not None and bool(encrypted) != bool(volume.encryption_key_id):
            return _retype_encryption(db, volume, vt, bool(encrypted))
        volume.volume_type = vt.name
        db.commit()
        return obj_to_dict(volume)

    else:
        raise HTTPException(status_code=400, detail=f"Unknown action: {list(payload.keys())}")
