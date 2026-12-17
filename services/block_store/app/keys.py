"""Encryption keys of volumes. The passphrase lives in key-manager; block-store keeps only its id on the volume and snapshot
rows and tells key-manager when nothing uses a key any more."""
import requests
from fastapi import HTTPException
from shared.catalog import CatalogError
from shared.internal import internal_headers
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import log
from .models import Snapshot, Volume, VolumeBackup

TIMEOUT = 10


def _url() -> str:
    from shared import catalog

    return catalog.url("key-manager").rstrip("/")


def create(project_id: str | None, name: str) -> str:
    """A new random passphrase for a volume, as the id of a key-manager secret. 502 when key-manager cannot be reached."""
    try:
        response = requests.post(f"{_url()}/internal/secrets", json={"project_id": project_id or "default", "name": name},
                                 headers=internal_headers(), timeout=TIMEOUT)
    except (CatalogError, requests.RequestException) as exc:
        raise HTTPException(status_code=502, detail=f"key-manager unreachable: {exc}") from exc
    if response.status_code != 201:
        raise HTTPException(status_code=502, detail=f"key-manager answered {response.status_code}")
    return response.json()["id"]


def copy(key_id: str, project_id: str | None, name: str) -> str:
    """Id of a new key with the passphrase of `key_id` (key-manager copies it; the value never comes here). 502 on failure."""
    from shared import key_client

    try:
        return key_client.copy_key(key_id, project_id or "default", name)
    except (CatalogError, RuntimeError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


def delete(key_id: str) -> None:
    """Best effort: a key that stays behind is garbage, not a failure of the request that dropped its last user."""
    try:
        response = requests.delete(f"{_url()}/internal/secrets/{key_id}", headers=internal_headers(), timeout=TIMEOUT)
        if response.status_code >= 400:
            log.warning("key %s not deleted: key-manager answered %s", key_id, response.status_code)
    except (CatalogError, requests.RequestException) as exc:
        log.warning("key %s not deleted: %s", key_id, exc)


def in_use(db: Session, key_id: str, volume_id: str | None = None, snapshot_id: str | None = None,
           backup_id: str | None = None) -> bool:
    """True when a volume, snapshot or backup other than the ones named still refers to the key."""
    volumes = select(Volume.id).where(Volume.encryption_key_id == key_id)
    snapshots = select(Snapshot.id).where(Snapshot.encryption_key_id == key_id)
    backups = select(VolumeBackup.id).where(VolumeBackup.encryption_key_id == key_id)
    if volume_id:
        volumes = volumes.where(Volume.id != volume_id)
    if snapshot_id:
        snapshots = snapshots.where(Snapshot.id != snapshot_id)
    if backup_id:
        backups = backups.where(VolumeBackup.id != backup_id)
    return any(db.scalar(q.limit(1)) is not None for q in (volumes, snapshots, backups))


def release(db: Session, key_id: str | None, volume_id: str | None = None, snapshot_id: str | None = None,
            backup_id: str | None = None) -> bool:
    """Drop the key when nothing but the named volume/snapshot/backup (which is going away) uses it. True when it was deleted."""
    if not key_id or in_use(db, key_id, volume_id, snapshot_id, backup_id):
        return False
    delete(key_id)
    return True
