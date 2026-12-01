import logging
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


def disconnect(volume_id: str, host: str | None, rpc) -> None:
    """Log out of the volume's iSCSI session (if it has one) and tell its storage node to stop exporting it."""
    session = iscsi.find_session(volume_id)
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
