"""The TOTP secret of a user lives in key-manager: auth keeps only its id. key-manager makes a random 256-bit passphrase
(`/internal/secrets`); the first 20 bytes of it are the TOTP key (the length RFC 4226 recommends, short enough to type)."""
import base64

import requests
from fastapi import HTTPException
from shared import services
from shared.internal import internal_headers
from sqlalchemy.orm import Session

from .config import log
from .tokens import _build_catalog

TIMEOUT = 10
KEY_BYTES = 20


def _url(db: Session) -> str:
    """The key-manager address. Auth is the catalog, so it reads its own table (asking itself over HTTP would loop)."""
    import os

    override = os.environ.get(services.by_name("key-manager").url_key.upper(), "").strip()
    if override:
        return override.rstrip("/")
    for item in _build_catalog(db):
        if item["name"] == "key-manager":
            endpoints = {e["interface"]: e["url"] for e in item["endpoints"]}
            url = endpoints.get("internal") or next(iter(endpoints.values()), None)
            if url:
                return url.rstrip("/")
    raise HTTPException(status_code=502, detail="key-manager is not in the catalog")


def _call(method: str, db: Session, path: str, **kwargs):
    try:
        return getattr(requests, method)(f"{_url(db)}{path}", headers=internal_headers(), timeout=TIMEOUT, **kwargs)
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"key-manager unreachable: {exc}") from exc


def create(db: Session, project_id: str, name: str) -> str:
    """A new secret for a user, as the id of a key-manager secret."""
    response = _call("post", db, "/internal/secrets", json={"project_id": project_id, "name": name})
    if response.status_code != 201:
        raise HTTPException(status_code=502, detail=f"key-manager answered {response.status_code}")
    return response.json()["id"]


def read(db: Session, secret_id: str) -> bytes:
    """The TOTP key of a secret. 502 when key-manager cannot give it: a login is then refused, never let through."""
    response = _call("get", db, f"/internal/secrets/{secret_id}")
    if response.status_code != 200:
        raise HTTPException(status_code=502, detail=f"key-manager answered {response.status_code}")
    return base64.b64decode(response.json()["payload"])[:KEY_BYTES]


def delete(db: Session, secret_id: str | None) -> None:
    """Best effort: a secret that stays behind is garbage, not a reason to keep MFA on."""
    if not secret_id:
        return
    try:
        response = _call("delete", db, f"/internal/secrets/{secret_id}")
        if response.status_code >= 400:
            log.warning("mfa secret %s not deleted: key-manager answered %s", secret_id, response.status_code)
    except HTTPException as exc:
        log.warning("mfa secret %s not deleted: %s", secret_id, exc.detail)


def store_value(db: Session, project_id: str, name: str, value: str) -> str:
    """Keep a given value (the client secret of an identity provider) in key-manager; its id is returned."""
    response = _call("post", db, "/internal/secrets", json={"project_id": project_id, "name": name, "payload": value})
    if response.status_code != 201:
        raise HTTPException(status_code=502, detail=f"key-manager answered {response.status_code}")
    return response.json()["id"]


def read_value(db: Session, secret_id: str) -> str:
    """A value kept with store_value. 502 when key-manager cannot give it."""
    response = _call("get", db, f"/internal/secrets/{secret_id}")
    if response.status_code != 200:
        raise HTTPException(status_code=502, detail=f"key-manager answered {response.status_code}")
    return response.json()["payload"]
