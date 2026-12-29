import json
import logging
import os
import time
from pathlib import Path

from shared.rpc import host_queue

from shared import key_client

from . import iscsi, libvirt_driver
from .config import COMPUTE_HOST, INSTANCE_DIR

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
        libvirt_driver.attach_disk(domain, path, target, disk_format, serial=volume["volume_id"], **qos_limits(volume), **extra)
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


# Copies in progress, one file per volume: what a restarted worker needs to finish them (no secrets: paths, hosts, limits).
JOURNAL_DIR = Path(os.getenv("VOLUME_MIGRATION_JOURNAL_DIR", str(INSTANCE_DIR.parent / "volume-migrations")))


def journal(payload: dict) -> None:
    """Write the entry of a copy, replacing it whole and durably: after a power cut it decides which volume may be deleted."""
    JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
    path = JOURNAL_DIR / f"{payload['volume']['volume_id']}.json"
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as handle:
        json.dump(payload, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    directory = os.open(JOURNAL_DIR, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def journaled(volume_id: str) -> dict | None:
    try:
        return json.loads((JOURNAL_DIR / f"{volume_id}.json").read_text())
    except (OSError, ValueError):
        return None


def forget(volume_id: str) -> None:
    (JOURNAL_DIR / f"{volume_id}.json").unlink(missing_ok=True)


def pending() -> list[dict]:
    entries = []
    for path in sorted(JOURNAL_DIR.glob("*.json")):
        try:
            entries.append(json.loads(path.read_text()))
        except (OSError, ValueError) as exc:
            log.error("cannot read the volume migration journal %s: %s", path.name, exc)
    return entries


def migrate_attached_volume(payload: dict, rpc, update_server=None, should_stop=None) -> None:
    """Move the disk of an attached volume to its new volume while the guest runs, then tell block-store's workers how it went.

    block-store made the new volume (`new_volume`: on the other backend, or an LV on another storage node) and cast this.
    The copy is libvirt's blockCopy plus a pivot (libvirt_driver.block_copy). On success the worker that owns the old volume
    deletes it and updates the record (`finish_online_migration`); on failure the worker that owns the new volume deletes
    that and the old one stays (`abort_online_migration`). A failure after the pivot keeps both and is reported as a
    warning: the guest may already write to the new one while its saved definition still names the old.

    The journal entry carries `_old_device`, `_old_session` and, from the moment the copy is about to pivot, `_pivoting`
    and `_dest`. A run that finds that mark and a guest no longer provably on the old disk finishes without copying.

    `should_stop` (a cancel on request) is asked before the new volume is reached and during the copy, never after the
    pivot mark; a cancelled copy is reported like a failure, marked `cancelled`.
    """
    domain = payload.get("libvirt_domain_name")
    if not domain:
        raise RuntimeError("server has no libvirt domain name")
    old, new = payload["volume"], payload["new_volume"]
    volume_id = old["volume_id"]
    target = old.get("target_dev") or _target_dev(volume_id)

    if payload.get("_pivoting") and not _still_on(domain, target, payload.get("_old_device")):
        _finish_after_restart(payload, rpc, update_server, domain, target)
        return

    # read before the copy: afterwards the domain names the new device
    old_device = libvirt_driver.disk_source(domain, target)
    old_session = iscsi.session_of(old_device or "") if _is_remote(old) else None
    entry = {**payload, "_old_device": old_device, "_old_session": old_session, "_pivoting": False}
    journal(entry)
    if should_stop and should_stop():
        log.info("online migration of volume %s cancelled before the copy started", volume_id)
        report_migration_failure(payload, rpc, "cancelled on request before the copy started", cancelled=True)
        return
    try:
        dest = connect(new, rpc)
        if new.get("backend") == "nfs":
            _wait_for_file(dest)
        secret = luks_secret_for(old)
    except Exception as exc:
        log.error("could not reach the new volume of %s, or its key: %s", volume_id, exc)
        report_migration_failure(payload, rpc, f"new volume unreachable: {exc}")
        return
    try:
        libvirt_driver.block_copy(domain, target, dest, timeout=MIGRATION_TIMEOUT, should_stop=should_stop,
                                  on_pivot=lambda: journal({**entry, "_pivoting": True, "_dest": str(dest)}), **qos_limits(old),
                                  **({"encryption_secret": secret} if secret else {}))
    except libvirt_driver.AfterPivotError as exc:
        log.error("volume %s: failure after the pivot, keeping both volumes: %s", volume_id, exc)
        _moved_keeping_both(payload, rpc, update_server, dest, f"the guest was switched to the new volume but: {exc}")
        return
    except Exception as exc:
        if isinstance(exc, libvirt_driver.MigrationCancelled):
            log.info("online migration of volume %s cancelled on request, the guest stays on the old volume", volume_id)
        else:
            log.error("online migration of volume %s failed, the guest stays on the old volume: %s", volume_id, exc)
        if _is_remote(new):
            try:
                _drop_copy_session(volume_id, new.get("host"), rpc, iscsi.session_of(dest), other=old)
            except Exception as cleanup:
                log.warning("could not close the session to the new volume of %s: %s", volume_id, cleanup)
        report_migration_failure(payload, rpc, str(exc), cancelled=isinstance(exc, libvirt_driver.MigrationCancelled))
        return
    _moved(payload, rpc, update_server, dest, old_session)
    log.info("volume %s of %s moved to %s", volume_id, domain, new["path"])


NFS_FILE_WAIT_SECONDS = 15


def _wait_for_file(path: Path) -> None:
    """Return once this node sees the NFS file another node has just made (NFS clients cache directories), or raise: the share
    is not mounted here."""
    deadline = time.monotonic() + NFS_FILE_WAIT_SECONDS
    while True:
        try:
            if path.name in os.listdir(path.parent):   # opening the directory makes the client check it again
                return
        except FileNotFoundError:
            pass
        if time.monotonic() >= deadline:
            raise RuntimeError(f"{path} is not on this node; is the NFS share mounted?")
        time.sleep(1)


def _still_on(domain: str, target: str, device: str | None) -> bool:
    """True only when the guest runs and its disk is `device`: then no pivot happened."""
    try:
        return (libvirt_driver.domain_state(domain) not in (None, "SHUTOFF", "SUSPENDED")
                and libvirt_driver.disk_source(domain, target) == device)
    except Exception as exc:
        log.warning("cannot tell which disk %s of %s is on: %s", target, domain, exc)
        return False


def _finish_after_restart(payload: dict, rpc, update_server, domain: str, target: str) -> None:
    """The worker stopped around the pivot. The new volume was a full mirror by then, so the record and the definition go to
    it; unless the guest is seen on it, the old volume is kept as well."""
    old, dest = payload["volume"], payload["_dest"]
    warning = None
    try:
        if libvirt_driver.disk_source(domain, target) != dest:
            warning = "the compute worker restarted around the switch to the new volume and the guest was not seen on it"
        else:
            libvirt_driver.set_live_throttle(domain, target, dest, **qos_limits(old))
        key_id = old.get("encryption_key_id")
        libvirt_driver.save_disk(domain, target, dest, **qos_limits(old),
                                 **({"encryption_secret": libvirt_driver.luks_secret_uuid(key_id)} if key_id else {}))
    except Exception as exc:
        warning = f"the compute worker restarted around the switch to the new volume and could not check the guest: {exc}"
    if warning:
        _moved_keeping_both(payload, rpc, update_server, dest, warning)
        return
    session = payload.get("_old_session")
    _moved(payload, rpc, update_server, dest, tuple(session) if session else None)


def _old_owner(payload: dict) -> str:
    old = payload["volume"]
    return host_queue("block-store", old.get("host") if not _is_rbd(old.get("path")) else None)


def _finished(payload: dict, rpc, **extra) -> None:
    new = payload["new_volume"]
    rpc.cast(_old_owner(payload), "finish_online_migration", {
        "volume_id": payload["volume"]["volume_id"], "old": payload["volume"],
        "new": {"path": new["path"], "backend": new["backend"], "host": new.get("host")}, **extra})


def _set_disk_path(payload: dict, update_server, dest) -> None:
    """Rebuild and unrescue redefine the server with its recorded disk path: a moved root disk changes it."""
    if payload.get("root") and update_server:
        update_server(payload["id"], {"disk_path": str(dest)})


def _moved(payload: dict, rpc, update_server, dest, old_session: tuple[str, str] | None) -> None:
    old = payload["volume"]
    _set_disk_path(payload, update_server, dest)
    if _is_remote(old):
        try:
            _drop_copy_session(old["volume_id"], old.get("host"), rpc, old_session, other=payload["new_volume"])
        except Exception as exc:
            log.warning("could not close the session to the old volume of %s: %s", old["volume_id"], exc)
    _finished(payload, rpc)


def _moved_keeping_both(payload: dict, rpc, update_server, dest, warning: str) -> None:
    _set_disk_path(payload, update_server, dest)
    _finished(payload, rpc, keep_source=True, warning=warning)


def _drop_copy_session(volume_id: str, host: str | None, rpc, session: tuple[str, str] | None, *, other: dict) -> None:
    """Close the session of one of the two copies of a volume. When the `other` copy is on a remote LV too, both targets have
    the same name: without knowing which session is meant, none is closed (a wrong guess cuts the disk the guest is on)."""
    if session is None and _is_remote(other):
        log.warning("cannot tell which iSCSI session of volume %s belongs to %s; leaving both open", volume_id, host)
        return
    disconnect(volume_id, host, rpc, session=session)


def report_migration_failure(payload: dict, rpc, error: str, cancelled: bool = False) -> None:
    """Tell the block-store worker that owns the new volume to delete it and put the record back (the old volume was never touched).
    `cancelled`: the copy was stopped on request, not by a failure."""
    old, new = payload.get("volume") or {}, payload.get("new_volume") or {}
    queue = host_queue("block-store", new.get("host") if not _is_rbd(new.get("path")) else None)
    rpc.cast(queue, "abort_online_migration", {
        "volume_id": old.get("volume_id") or new.get("volume_id"), "old": old,
        "new": {"path": new.get("path"), "backend": new.get("backend"), "host": new.get("host")}, "error": error,
        **({"cancelled": True} if cancelled else {}),
    })
