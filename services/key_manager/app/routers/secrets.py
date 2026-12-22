"""Secrets of a project."""
from fastapi import APIRouter, Depends, HTTPException
from shared.auth_middleware import require_auth
from shared.domain import owns, visible_projects
from sqlalchemy import select

from ..crypto import cipher
from ..db import DB
from ..models import Secret
from ..schemas import SecretIn, SecretOut

router = APIRouter()


@router.post("/secrets", response_model=SecretOut, status_code=201)
def create_secret(payload: SecretIn, db: DB, user: dict = Depends(require_auth)):
    project_id = user.get("project_id", "default")
    if payload.secret_type == "certificate":   # image signing reads it as one; refuse anything else now, not at boot
        from cryptography import x509
        try:
            x509.load_pem_x509_certificate(payload.payload.encode("utf-8"))
        except ValueError:
            raise HTTPException(status_code=400, detail="a certificate secret must hold one X.509 certificate in PEM") from None
    encrypted_bytes = cipher.encrypt(payload.payload.encode("utf-8"))
    secret = Secret(
        name=payload.name,
        secret_type=payload.secret_type,
        encrypted_payload=encrypted_bytes.decode("utf-8"),
        algorithm=payload.algorithm,
        bit_length=payload.bit_length,
        mode=payload.mode,
        project_id=project_id,
    )
    db.add(secret)
    db.commit()
    db.refresh(secret)
    return SecretOut(
        id=secret.id,
        name=secret.name,
        secret_type=secret.secret_type,
        payload=None,
        algorithm=secret.algorithm,
        bit_length=secret.bit_length,
        mode=secret.mode,
        project_id=secret.project_id,
        created_at=secret.created_at,
        updated_at=secret.updated_at,
    )


@router.get("/secrets", response_model=list[SecretOut])
def list_secrets(db: DB, user: dict = Depends(require_auth)):
    user.get("project_id", "default")
    stmt = select(Secret)
    if (ids := visible_projects(user)) is not None:
        stmt = stmt.where(Secret.project_id.in_(ids))
    secrets = db.scalars(stmt).all()
    return [
        SecretOut(
            id=s.id,
            name=s.name,
            secret_type=s.secret_type,
            payload=None,
            algorithm=s.algorithm,
            bit_length=s.bit_length,
            mode=s.mode,
            project_id=s.project_id,
            created_at=s.created_at,
            updated_at=s.updated_at,
        )
        for s in secrets
    ]


@router.get("/secrets/{secret_id}", response_model=SecretOut)
def get_secret(secret_id: str, db: DB, user: dict = Depends(require_auth)):
    secret = db.get(Secret, secret_id)
    if not secret:
        raise HTTPException(status_code=404, detail="Secret not found")
    if not owns(user, secret.project_id):
        raise HTTPException(status_code=403, detail="Forbidden")

    decrypted_bytes = cipher.decrypt(secret.encrypted_payload.encode("utf-8"))
    decrypted_payload = decrypted_bytes.decode("utf-8")

    return SecretOut(
        id=secret.id,
        name=secret.name,
        secret_type=secret.secret_type,
        payload=decrypted_payload,
        algorithm=secret.algorithm,
        bit_length=secret.bit_length,
        mode=secret.mode,
        project_id=secret.project_id,
        created_at=secret.created_at,
        updated_at=secret.updated_at,
    )


@router.delete("/secrets/{secret_id}", status_code=204)
def delete_secret(secret_id: str, db: DB, user: dict = Depends(require_auth)):
    secret = db.get(Secret, secret_id)
    if not secret:
        raise HTTPException(status_code=404, detail="Secret not found")
    if not owns(user, secret.project_id):
        raise HTTPException(status_code=403, detail="Forbidden")

    db.delete(secret)
    db.commit()
