from typing import Annotated
import base64
import hashlib

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa
from fastapi import APIRouter, Depends, HTTPException
from shared import policy
from shared.auth_middleware import CurrentUser
from shared.domain import owns, sees_all
from sqlalchemy import select

from ..db import DB
from ..lookups import keypair_owner, keypair_visible, require_keypair
from ..models import Keypair
from ..schemas import KeypairImportIn, KeypairIn
from ..serializers import obj_to_dict

router = APIRouter()


def public_key_fingerprint(public_key: str) -> str:
    parts = public_key.strip().split()
    if len(parts) < 2:
        raise HTTPException(status_code=400, detail="public key must be in OpenSSH authorized_keys format")
    try:
        key_blob = base64.b64decode(parts[1].encode("ascii"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail="public key base64 payload is invalid") from exc
    digest = base64.b64encode(hashlib.sha256(key_blob).digest()).decode("ascii").rstrip("=")
    return f"SHA256:{digest}"


def generate_keypair_material(key_type: str = "rsa") -> tuple[str, str]:
    """Generate an SSH key pair. Returns (private_key_pem, public_key_openssh)."""
    if key_type == "ed25519":
        private_key = ed25519.Ed25519PrivateKey.generate()
        # Ed25519 has no "TraditionalOpenSSL" PKCS1 form — PEM here is PKCS8, which
        # OpenSSH, PuTTYgen, and every mainstream SSH client accept transparently.
        private_pem = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")
    else:
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private_pem = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")
    public_key = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    ).decode("ascii")
    return private_pem, public_key


def _owner_and_project(payload, current: dict) -> tuple[str, str | None]:
    """Who a new keypair belongs to and the project it is made in. Naming another user is for an admin, or for a domain
    admin with a project of its domain."""
    owner = keypair_owner(current, payload.user_id)
    if owner == current.get("sub"):
        return owner, current.get("project_id")
    if not sees_all(current) and not (payload.project_id and owns(current, payload.project_id)):
        raise HTTPException(status_code=403, detail="a domain admin makes keypairs only in a project of its domain")
    return owner, payload.project_id


def _refuse_taken(db, name: str, owner: str) -> None:
    if db.scalar(select(Keypair.id).where(Keypair.name == name, Keypair.user_id == owner)):
        raise HTTPException(status_code=409, detail=f"keypair '{name}' already exists")


@router.post("/keypairs", status_code=201)
def create_keypair(payload: KeypairIn, current: Annotated[dict, Depends(policy.require("compute:keypair:create"))], db: DB):
    owner, project_id = _owner_and_project(payload, current)
    _refuse_taken(db, payload.name, owner)
    key_type = payload.key_type if payload.key_type in ("rsa", "ed25519") else "rsa"
    private_key, public_key = generate_keypair_material(key_type)
    keypair = Keypair(name=payload.name, public_key=public_key, fingerprint=public_key_fingerprint(public_key), key_type=key_type,
                      user_id=owner, project_id=project_id)
    db.add(keypair)
    db.commit()
    db.refresh(keypair)
    data = obj_to_dict(keypair)
    data["private_key"] = private_key
    return data


@router.post("/keypairs/import", status_code=201)
def import_keypair(payload: KeypairImportIn, current: Annotated[dict, Depends(policy.require("compute:keypair:create"))], db: DB):
    owner, project_id = _owner_and_project(payload, current)
    _refuse_taken(db, payload.name, owner)
    public_key = payload.public_key.strip()
    keypair = Keypair(name=payload.name, public_key=public_key, fingerprint=public_key_fingerprint(public_key),
                      user_id=owner, project_id=project_id)
    db.add(keypair)
    db.commit()
    db.refresh(keypair)
    return obj_to_dict(keypair)


@router.get("/keypairs")
def list_keypairs(current: CurrentUser, db: DB, user_id: str | None = None):
    """The caller's keypairs, or (admins) those of `user_id`. An admin's own list also shows the keypairs that have no
    owner, kept from before keypairs had one."""
    owner = keypair_owner(current, user_id)
    q = select(Keypair).where(Keypair.user_id == owner)
    if user_id is None and sees_all(current):
        q = select(Keypair).where((Keypair.user_id == owner) | Keypair.user_id.is_(None))
    rows = db.scalars(q.order_by(Keypair.created_at)).all()
    return {"items": [obj_to_dict(k) for k in rows if keypair_visible(current, k, owner)]}


@router.get("/keypairs/{name}")
def show_keypair(name: str, current: CurrentUser, db: DB, user_id: str | None = None):
    return obj_to_dict(require_keypair(db, name, current, user_id))


@router.delete("/keypairs/{name}")
def delete_keypair(name: str, current: Annotated[dict, Depends(policy.require("compute:keypair:delete"))], db: DB,
                   user_id: str | None = None):
    keypair = require_keypair(db, name, current, user_id)
    db.delete(keypair)
    db.commit()
    return {"status": "deleted", "id": keypair.id, "name": keypair.name}
