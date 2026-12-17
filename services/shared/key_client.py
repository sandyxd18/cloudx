"""Read a volume's passphrase from key-manager, for the workers that format or attach an encrypted volume.

The passphrase is never put in a command line, a log line or a message: callers get it as a 0600 file on tmpfs that is
removed when the `with` block ends, and as a string only inside libvirt's secret call.
"""
import os
import tempfile
from contextlib import contextmanager
from typing import Iterator

import requests

from . import catalog
from .internal import internal_headers

TIMEOUT = 15


def fetch_passphrase(key_id: str) -> str:
    """The passphrase of key `key_id`. The error names the key and the HTTP status, never the answer."""
    try:
        url = catalog.url("key-manager").rstrip("/")
        response = requests.get(f"{url}/internal/secrets/{key_id}", headers=internal_headers(), timeout=TIMEOUT)
    except (catalog.CatalogError, requests.RequestException) as exc:
        raise RuntimeError(f"key-manager unreachable while reading key {key_id}: {type(exc).__name__}") from None
    if response.status_code != 200:
        raise RuntimeError(f"key-manager answered {response.status_code} for key {key_id}")
    return response.json()["payload"]


def _url() -> str:
    return catalog.url("key-manager").rstrip("/")


def copy_key(key_id: str, project_id: str, name: str) -> str:
    """Id of a new key-manager secret with the value of `key_id`, owned by `project_id`. key-manager copies the value
    itself: it never comes here. Errors name the key and the HTTP status."""
    try:
        response = requests.post(f"{_url()}/internal/secrets/{key_id}/copy", json={"project_id": project_id, "name": name},
                                 headers=internal_headers(), timeout=TIMEOUT)
    except (catalog.CatalogError, requests.RequestException) as exc:
        raise RuntimeError(f"key-manager unreachable while copying key {key_id}: {type(exc).__name__}") from None
    if response.status_code != 201:
        raise RuntimeError(f"key-manager answered {response.status_code} when copying key {key_id}")
    return response.json()["id"]


def delete_key(key_id: str) -> bool:
    """Best effort (a key left behind is garbage, not a failure): True when key-manager confirmed it."""
    try:
        response = requests.delete(f"{_url()}/internal/secrets/{key_id}", headers=internal_headers(), timeout=TIMEOUT)
    except (catalog.CatalogError, requests.RequestException):
        return False
    return response.status_code < 400


def _tmpfs_dir() -> str | None:
    return "/dev/shm" if os.path.isdir("/dev/shm") and os.access("/dev/shm", os.W_OK) else None


@contextmanager
def passphrase_file(key_id: str) -> Iterator[str]:
    """Path of a 0600 file holding the passphrase of `key_id` (tmpfs when there is one), removed on exit, error or not."""
    passphrase = fetch_passphrase(key_id)
    fd, path = tempfile.mkstemp(prefix=".luks-", dir=_tmpfs_dir())
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(passphrase)
        yield path
    finally:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
