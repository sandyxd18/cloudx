"""Secrets of a project."""
import base64
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from shared import policy
from shared.domain import visible_projects
from sqlalchemy import select

from .. import acl
from ..access import aware, expired, secret_or_404
from ..crypto import cipher
from ..db import DB
from ..models import Secret
from ..schemas import MetadataIn, MetadataItemIn, MetadataValueIn, SecretIn, SecretOut, SecretPayloadIn
from ..secret_store import check_metadata, check_payload, create_secret

router = APIRouter()

Caller = lambda action: Annotated[dict, Depends(policy.require(action))]   # noqa: E731


def secret_out(secret: Secret, with_payload: bool = False) -> SecretOut:
    payload = None
    if with_payload and secret.encrypted_payload:
        payload = cipher.decrypt(secret.encrypted_payload.encode("utf-8")).decode("utf-8")
    return SecretOut(
        id=secret.id, name=secret.name, secret_type=secret.secret_type, payload=payload, has_payload=secret.encrypted_payload is not None,
        payload_content_type=secret.payload_content_type, payload_content_encoding=secret.payload_content_encoding,
        algorithm=secret.algorithm, bit_length=secret.bit_length, mode=secret.mode, expiration=aware(secret.expiration),
        metadata=json.loads(secret.meta_json or "{}"), creator_id=secret.creator_id, project_id=secret.project_id,
        created_at=secret.created_at, updated_at=secret.updated_at,
    )


@router.post("/secrets", response_model=SecretOut, status_code=201)
def create(body: SecretIn, db: DB, user: Caller("key-manager:secret:create")):
    secret = create_secret(db, user=user, name=body.name, secret_type=body.secret_type, payload=body.payload,
                           algorithm=body.algorithm, bit_length=body.bit_length, mode=body.mode,
                           content_type=body.payload_content_type, encoding=body.payload_content_encoding,
                           expiration=body.expiration, metadata=body.metadata)
    db.commit()
    db.refresh(secret)
    return secret_out(secret)


@router.get("/secrets", response_model=list[SecretOut])
def list_secrets(db: DB, user: Caller("key-manager:secret:list"), name: str | None = None, secret_type: str | None = None,
                 limit: Annotated[int, Query(ge=1, le=1000)] = 100, offset: Annotated[int, Query(ge=0)] = 0):
    stmt = select(Secret)
    if (ids := visible_projects(user)) is not None:
        stmt = stmt.where(Secret.project_id.in_(ids))
    if name is not None:
        stmt = stmt.where(Secret.name == name)
    if secret_type is not None:
        stmt = stmt.where(Secret.secret_type == secret_type)
    rows = db.scalars(stmt.order_by(Secret.created_at, Secret.id)).all()
    acls = acl.load_all(db, "secret")
    shown = [s for s in rows if not expired(s) and acl.may_read(user, s, acls.get(s.id))]   # a private secret is not even listed
    return [secret_out(s) for s in shown[offset:offset + limit]]


@router.get("/secrets/{secret_id}", response_model=SecretOut)
def get_secret(secret_id: str, db: DB, user: Caller("key-manager:secret:show")):
    secret = secret_or_404(db, user, secret_id, write=False)
    try:   # show still carries the payload (older clients read it there), but only for who may read /payload
        policy.check("key-manager:secret:payload", user)
    except HTTPException:
        return secret_out(secret)
    return secret_out(secret, with_payload=True)


@router.put("/secrets/{secret_id}", status_code=204)
def set_payload(secret_id: str, body: SecretPayloadIn, db: DB, user: Caller("key-manager:secret:update")):
    """The payload of a secret that was made without one. It is given once."""
    secret = secret_or_404(db, user, secret_id)
    if secret.encrypted_payload is not None:
        raise HTTPException(status_code=409, detail="the secret already has a payload")
    check_payload(body.payload, body.payload_content_encoding)
    secret.encrypted_payload = cipher.encrypt(body.payload.encode("utf-8")).decode("utf-8")
    secret.payload_content_type = body.payload_content_type or "text/plain"
    secret.payload_content_encoding = body.payload_content_encoding
    db.commit()
    return Response(status_code=204)


@router.get("/secrets/{secret_id}/payload")
def get_payload(secret_id: str, db: DB, user: Caller("key-manager:secret:payload")):
    """The payload as it was given: raw bytes (base64 decoded), with its content type."""
    secret = secret_or_404(db, user, secret_id, write=False)
    if secret.encrypted_payload is None:
        raise HTTPException(status_code=404, detail="the secret has no payload yet")
    text = cipher.decrypt(secret.encrypted_payload.encode("utf-8")).decode("utf-8")
    body = base64.b64decode(text) if secret.payload_content_encoding == "base64" else text.encode("utf-8")
    return Response(content=body, media_type=secret.payload_content_type or "text/plain")


@router.delete("/secrets/{secret_id}", status_code=204)
def delete_secret(secret_id: str, db: DB, user: Caller("key-manager:secret:delete"), force: bool = False):
    secret = secret_or_404(db, user, secret_id, allow_expired=True)
    acl.guard_delete(db, user, "secret", secret.id, force)
    acl.forget(db, "secret", secret.id)
    db.delete(secret)
    db.commit()
    return Response(status_code=204)


# ── metadata ──────────────────────────────────────────────────────────────────

def _metadata(secret: Secret) -> dict[str, str]:
    return json.loads(secret.meta_json or "{}")


def _save(db, secret: Secret, metadata: dict[str, str]) -> None:
    secret.meta_json = json.dumps(check_metadata(metadata))
    db.commit()


@router.get("/secrets/{secret_id}/metadata")
def get_metadata(secret_id: str, db: DB, user: Caller("key-manager:secret:metadata")):
    return {"metadata": _metadata(secret_or_404(db, user, secret_id, write=False))}


@router.put("/secrets/{secret_id}/metadata")
def replace_metadata(secret_id: str, body: MetadataIn, db: DB, user: Caller("key-manager:secret:metadata")):
    secret = secret_or_404(db, user, secret_id)
    _save(db, secret, dict(body.metadata))
    return {"metadata": _metadata(secret)}


@router.post("/secrets/{secret_id}/metadata", status_code=201)
def add_metadata(secret_id: str, body: MetadataItemIn, db: DB, user: Caller("key-manager:secret:metadata")):
    secret = secret_or_404(db, user, secret_id)
    metadata = _metadata(secret)
    if body.key in metadata:
        raise HTTPException(status_code=409, detail=f"metadata key {body.key} exists; PUT it to change it")
    _save(db, secret, {**metadata, body.key: body.value})
    return {"key": body.key, "value": body.value}


@router.get("/secrets/{secret_id}/metadata/{key}")
def get_metadata_key(secret_id: str, key: str, db: DB, user: Caller("key-manager:secret:metadata")):
    metadata = _metadata(secret_or_404(db, user, secret_id, write=False))
    if key not in metadata:
        raise HTTPException(status_code=404, detail="metadata key not found")
    return {"key": key, "value": metadata[key]}


@router.put("/secrets/{secret_id}/metadata/{key}")
def set_metadata_key(secret_id: str, key: str, body: MetadataValueIn, db: DB, user: Caller("key-manager:secret:metadata")):
    secret = secret_or_404(db, user, secret_id)
    _save(db, secret, {**_metadata(secret), key: body.value})
    return {"key": key, "value": body.value}


@router.delete("/secrets/{secret_id}/metadata/{key}", status_code=204)
def delete_metadata_key(secret_id: str, key: str, db: DB, user: Caller("key-manager:secret:metadata")):
    secret = secret_or_404(db, user, secret_id)
    metadata = _metadata(secret)
    if key not in metadata:
        raise HTTPException(status_code=404, detail="metadata key not found")
    del metadata[key]
    _save(db, secret, metadata)
    return Response(status_code=204)
