import logging
import os
from pathlib import Path

from shared.rpc import host_queue

from shared import key_client

from . import iscsi, libvirt_driver
from .config import COMPUTE_HOST

log = logging.getLogger(__name__)

EXPORT_TIMEOUT = 60


def _target_dev(volume_id: str) -> str:
    letters = "bcdefghijklmnopqrstuvwxyz"
    index = sum(volume_id.encode("utf-8")) % len(letters)
    return f"sd{letters[index]}"


def _is_rbd(path) -> bool:
    return str(path).startswith("rbd:")


def _is_remote(volume: dict) -> bool:
    """An LV on another storage node (reached over iSCSI). An RBD image has no home node: every compute reaches it through Ceph."""
    return bool(volume.get("host")) and volume["host"] != COMPUTE_HOST and not _is_rbd(volume.get("path"))


def connect(volume: dict, rpc) -> Path:
    """Block device of *volume* on this node: its own path, or an iSCSI login when the LV lives on another storage node."""
    if not _is_remote(volume):
        return Path(volume["path"])
    volume_id = volume.get("volume_id") or volume["id"]
    info = rpc.call(
        host_queue("block-store", volume["host"]), "export_volume",
        {"volume_id": volume_id, "initiator_iqn": iscsi.initiator_iqn()}, timeout=EXPORT_TIMEOUT,
    )
    if info.get("error"):
        raise RuntimeError(f"storage node {volume['host']} refused to export volume {volume_id}: {info['error']}")
    return iscsi.login(info["portal"], info["target_iqn"], info.get("lun", 0))


def disconnect(volume_id: str, host: str | None, rpc, session: tuple[str, str] | None = None) -> None:
    """Log out of the volume's iSCSI session (`session`, else the one with the volume's name) and tell its storage node to
    stop exporting it."""
    session = session or iscsi.find_session(volume_id)
    if session:
        iscsi.logout(*session)
    if host and host != COMPUTE_HOST:
        reply = rpc.call(
            host_queue("block-store", host), "unexport_volume",
            {"volume_id": volume_id, "initiator_iqn": iscsi.initiator_iqn()}, timeout=EXPORT_TIMEOUT,
        )
        if reply.get("error"):
            log.warning("storage node %s could not unexport %s: %s", host, volume_id, reply["error"])


def qos_limits(volume: dict) -> dict:
    """The `max_iops` and `max_throughput` of a volume record, as keyword arguments for libvirt_driver.attach_disk. Empty when
    the volume type sets none, so a call without limits looks exactly as it did before."""
    return {key: volume[key] for key in ("max_iops", "max_throughput") if volume.get(key)}


def luks_secret_for(volume: dict) -> str | None:
    """UUID of the libvirt secret that unlocks `volume`, defined on this node first; None for a volume that is not encrypted.
    The passphrase is read from key-manager with the node's internal token and goes only into libvirt."""
    key_id = volume.get("encryption_key_id")
    if not key_id:
        return None
    return libvirt_driver.ensure_luks_secret(key_id, key_client.fetch_passphrase(key_id))


def release_luks_secret(volume: dict) -> None:
    """Drop the secret of an encrypted `volume` unless another disk on this node still names it."""
    key_id = volume.get("encryption_key_id")
    if key_id and not libvirt_driver.luks_secret_in_use(key_id):
        libvirt_driver.drop_luks_secret(key_id)


def attach_volume(payload: dict, rpc) -> dict:
    volume = payload["volume"]
    domain = payload.get("libvirt_domain_name")
    if not domain:
        raise RuntimeError("server has no libvirt domain name")
    path = connect(volume, rpc)
    if not _is_rbd(path) and not path.exists():
        raise RuntimeError(f"volume path does not exist: {path}")
    disk_format = "qcow2" if path.suffix == ".qcow2" else "raw"
    target = volume.get("target_dev") or _target_dev(volume["volume_id"])
    try:
        secret = luks_secret_for(volume)
        extra = {"encryption_secret": secret} if secret else {}
        libvirt_driver.attach_disk(domain, path, target, disk_format, **qos_limits(volume), **extra)
    except Exception:
        if _is_remote(volume):
            disconnect(volume["volume_id"], volume["host"], rpc)
        if volume.get("encryption_key_id"):
            try:
                release_luks_secret(volume)
            except Exception as exc:
                log.warning("could not drop the secret of volume %s: %s", volume.get("volume_id"), exc)
        raise
    return {"target_dev": target, "path": str(path)}


def detach_volume(payload: dict, rpc) -> dict:
    volume = payload["volume"]
    domain = payload.get("libvirt_domain_name")
    if not domain:
        raise RuntimeError("server has no libvirt domain name")
    session = iscsi.find_session(volume["volume_id"]) if _is_remote(volume) else None
    path = iscsi.device_path(*session) if session else Path(volume["path"])
    disk_format = "qcow2" if path.suffix == ".qcow2" else "raw"
    target = volume.get("target_dev") or _target_dev(volume["volume_id"])
    libvirt_driver.detach_disk(domain, path, target, disk_format)
    if _is_remote(volume):
        disconnect(volume["volume_id"], volume["host"], rpc)
    try:
        release_luks_secret(volume)
    except Exception as exc:
        log.warning("could not drop the secret of volume %s: %s", volume.get("volume_id"), exc)
    return {"target_dev": target, "path": str(path)}


MIGRATION_TIMEOUT = float(os.getenv("VOLUME_MIGRATION_TIMEOUT", "21600"))   # seconds a copy may take to catch up with the guest's writes


def migrate_attached_volume(payload: dict, rpc) -> None:
    """Move the disk of an attached data volume to its new volume while the guest runs, then tell block-store's workers how it went.

    block-store made the new volume on the other backend (`new_volume`) and cast this. The copy is libvirt's blockCopy plus a
    pivot (libvirt_driver.block_copy). On success the worker that owns the old volume deletes it and updates the record
    (`finish_online_migration`); on failure the worker that owns the new volume deletes that and the old one stays
    (`abort_online_migration`). A failure after the pivot keeps both and is reported as a warning: the guest may already
    write to the new one while its saved definition still names the old.
    """
    domain = payload.get("libvirt_domain_name")
    if not domain:
        raise RuntimeError("server has no libvirt domain name")
    old, new = payload["volume"], payload["new_volume"]
    volume_id = old["volume_id"]
    target = old.get("target_dev") or _target_dev(volume_id)
    old_queue = host_queue("block-store", old.get("host") if not _is_rbd(old.get("path")) else None)
    new_info = {"path": new["path"], "backend": new["backend"], "host": new.get("host")}

    # read before the copy: afterwards the domain names the new device
    old_session = iscsi.session_of(libvirt_driver.disk_source(domain, target) or "") if _is_remote(old) else None
    try:
        dest = connect(new, rpc)
    except Exception as exc:
        log.error("could not reach the new volume of %s: %s", volume_id, exc)
        report_migration_failure(payload, rpc, f"new volume unreachable: {exc}")
        return
    try:
        libvirt_driver.block_copy(domain, target, dest, timeout=MIGRATION_TIMEOUT, **qos_limits(old))
    except libvirt_driver.AfterPivotError as exc:
        log.error("volume %s: failure after the pivot, keeping both volumes: %s", volume_id, exc)
        rpc.cast(old_queue, "finish_online_migration", {"volume_id": volume_id, "old": old, "new": new_info, "keep_source": True,
                                                       "warning": f"the guest was switched to the new volume but: {exc}"})
        return
    except Exception as exc:
        log.error("online migration of volume %s failed, the guest stays on the old volume: %s", volume_id, exc)
        if _is_remote(new):
            try:
                _drop_copy_session(volume_id, new.get("host"), rpc, iscsi.session_of(dest), other=old)
            except Exception as cleanup:
                log.warning("could not close the session to the new volume of %s: %s", volume_id, cleanup)
        report_migration_failure(payload, rpc, str(exc))
        return
    if _is_remote(old):
        try:
            _drop_copy_session(volume_id, old.get("host"), rpc, old_session, other=new)
        except Exception as exc:
            log.warning("could not close the session to the old volume of %s: %s", volume_id, exc)
    rpc.cast(old_queue, "finish_online_migration", {"volume_id": volume_id, "old": old, "new": new_info})
    log.info("volume %s of %s moved to %s", volume_id, domain, new["path"])


def _drop_copy_session(volume_id: str, host: str | None, rpc, session: tuple[str, str] | None, *, other: dict) -> None:
    """Close the session of one of the two copies of a volume. When the `other` copy is on a remote LV too, both targets have
    the same name: without knowing which session is meant, none is closed (a wrong guess cuts the disk the guest is on)."""
    if session is None and _is_remote(other):
        log.warning("cannot tell which iSCSI session of volume %s belongs to %s; leaving both open", volume_id, host)
        return
    disconnect(volume_id, host, rpc, session=session)


def report_migration_failure(payload: dict, rpc, error: str) -> None:
    """Tell the block-store worker that owns the new volume to delete it and put the record back (the old volume was never touched)."""
    old, new = payload.get("volume") or {}, payload.get("new_volume") or {}
    queue = host_queue("block-store", new.get("host") if not _is_rbd(new.get("path")) else None)
    rpc.cast(queue, "abort_online_migration", {
        "volume_id": old.get("volume_id") or new.get("volume_id"), "old": old,
        "new": {"path": new.get("path"), "backend": new.get("backend"), "host": new.get("host")}, "error": error,
    })
