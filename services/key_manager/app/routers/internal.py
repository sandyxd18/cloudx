"""Service-to-service routes: keys of encrypted volumes, IdP secrets and so on (admin token or the internal token)."""
import base64
import secrets as _secrets

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from shared.auth_middleware import require_admin_or_internal

from .. import acl
from ..crypto import cipher
from ..db import DB
from ..models import Secret

router = APIRouter()


# --- Service-to-service: keys for volume encryption (never open: admin JWT or the internal token) ---

class InternalKeyIn(BaseModel):
    project_id: str
    name: str = Field(..., max_length=128)
    payload: str | None = Field(None, min_length=1, max_length=4096)   # a given value (e.g. an IdP client secret); none: a random passphrase


@router.post("/internal/secrets", status_code=201)
def create_internal_key(payload: InternalKeyIn, db: DB, _: dict = Depends(require_admin_or_internal)):
    """A random 256-bit passphrase for a volume, or the value given in `payload`. Only its id is returned; the value is read back with GET."""
    if payload.payload is not None:
        secret = Secret(name=payload.name, secret_type="opaque", project_id=payload.project_id,
                        encrypted_payload=cipher.encrypt(payload.payload.encode("utf-8")).decode("utf-8"))
    else:
        passphrase = base64.b64encode(_secrets.token_bytes(32)).decode("ascii")
        secret = Secret(
            name=payload.name, secret_type="passphrase", algorithm="aes", bit_length=256, mode="xts",
            encrypted_payload=cipher.encrypt(passphrase.encode("utf-8")).decode("utf-8"), project_id=payload.project_id,
        )
    db.add(secret)
    db.commit()
    return {"id": secret.id}


@router.get("/internal/secrets/{secret_id}")
def read_internal_key(secret_id: str, db: DB, _: dict = Depends(require_admin_or_internal)):
    secret = db.get(Secret, secret_id)
    if not secret:
        raise HTTPException(status_code=404, detail="Secret not found")
    return {"id": secret.id, "payload": cipher.decrypt(secret.encrypted_payload.encode("utf-8")).decode("utf-8"),
            "secret_type": secret.secret_type, "project_id": secret.project_id}


class InternalKeyCopyIn(BaseModel):
    project_id: str
    name: str = Field(..., max_length=128)


@router.post("/internal/secrets/{secret_id}/copy", status_code=201)
def copy_internal_key(secret_id: str, payload: InternalKeyCopyIn, db: DB, _: dict = Depends(require_admin_or_internal)):
    """A new secret with the same value, owned by `project_id`: an image of an encrypted volume, or a volume of such an
    image, keeps its own copy, so deleting one never makes another unreadable. The value never leaves key-manager."""
    source = db.get(Secret, secret_id)
    if not source:
        raise HTTPException(status_code=404, detail="Secret not found")
    secret = Secret(name=payload.name, secret_type=source.secret_type, algorithm=source.algorithm, bit_length=source.bit_length,
                    mode=source.mode, encrypted_payload=source.encrypted_payload, project_id=payload.project_id)
    db.add(secret)
    db.commit()
    return {"id": secret.id}


@router.delete("/internal/secrets/{secret_id}", status_code=204)
def delete_internal_key(secret_id: str, db: DB, _: dict = Depends(require_admin_or_internal)):
    secret = db.get(Secret, secret_id)
    if secret:  # idempotent: a key that is already gone is the wanted state
        acl.forget(db, "secret", secret.id)
        db.delete(secret)
        db.commit()
