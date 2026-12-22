"""Creating secrets: what a payload and its content type may be, and how it is stored."""
import base64
import binascii
import json
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy.orm import Session

from .access import aware, utcnow
from .crypto import cipher
from .models import Secret

SECRET_TYPES = ("symmetric", "public", "private", "passphrase", "certificate", "opaque", "rsa")   # rsa: what CLIs of 1.0 send
ENCODINGS = ("base64",)
MAX_METADATA_KEYS = 64
MAX_METADATA_VALUE = 256
MAX_METADATA_KEY = 128


def check_metadata(metadata: dict) -> dict[str, str]:
    if len(metadata) > MAX_METADATA_KEYS:
        raise HTTPException(status_code=400, detail=f"at most {MAX_METADATA_KEYS} metadata keys")
    for key, value in metadata.items():
        if not key or len(key) > MAX_METADATA_KEY or len(value) > MAX_METADATA_VALUE:
            raise HTTPException(status_code=400, detail=f"a metadata key is 1-{MAX_METADATA_KEY} characters and a value at most {MAX_METADATA_VALUE}")
    return metadata


def check_payload(payload: str, encoding: str | None) -> None:
    if payload == "":
        raise HTTPException(status_code=400, detail="payload must not be empty (leave it out to give it later)")
    if encoding is not None and encoding not in ENCODINGS:
        raise HTTPException(status_code=400, detail=f"payload_content_encoding must be one of {', '.join(ENCODINGS)}")
    if encoding == "base64":
        try:
            base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(status_code=400, detail="payload is not valid base64") from None


def check_certificate(payload: str) -> None:
    from cryptography import x509
    try:
        x509.load_pem_x509_certificate(payload.encode("utf-8"))
    except ValueError:   # image signing reads it as one; refuse anything else now, not at boot
        raise HTTPException(status_code=400, detail="a certificate secret must hold one X.509 certificate in PEM") from None


def check_expiration(expiration: datetime | None) -> datetime | None:
    if expiration is not None and aware(expiration) <= utcnow():
        raise HTTPException(status_code=400, detail="expiration must be in the future")
    return expiration


def create_secret(db: Session, *, user: dict, name: str, secret_type: str = "symmetric", payload: str | None = None,
                  algorithm: str | None = "aes", bit_length: int | None = 256, mode: str | None = "cbc",
                  content_type: str | None = None, encoding: str | None = None, expiration: datetime | None = None,
                  metadata: dict | None = None) -> Secret:
    """Validate and add (not commit) a secret of the caller's project."""
    if secret_type not in SECRET_TYPES:
        raise HTTPException(status_code=400, detail=f"secret_type must be one of {', '.join(SECRET_TYPES)}")
    if payload is not None:
        check_payload(payload, encoding)
        if secret_type == "certificate":
            check_certificate(payload)
    secret = Secret(
        name=name, secret_type=secret_type, algorithm=algorithm, bit_length=bit_length, mode=mode,
        project_id=user.get("project_id", "default"), creator_id=user.get("user_id"),
        expiration=check_expiration(expiration), meta_json=json.dumps(check_metadata(metadata or {})),
        payload_content_type=content_type or ("text/plain" if payload is not None else None),
        payload_content_encoding=encoding,
        encrypted_payload=cipher.encrypt(payload.encode("utf-8")).decode("utf-8") if payload is not None else None,
    )
    db.add(secret)
    return secret
