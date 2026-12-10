"""Security keys (WebAuthn, py_webauthn) as a second factor: registration and login ceremonies.

The relying party is AUTH_WEBAUTHN_RP_ID (a host name: WebAuthn does not work on an IP address) and the pages that may
use it are AUTH_WEBAUTHN_ORIGINS (comma-separated, e.g. https://cloud.example.org). Without an RP id the routes are 503.
A challenge lives 5 minutes in the database, so a ceremony begun on one controller can end on another, and is used once.
"""
import json
import os
from datetime import timedelta

import webauthn
from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.orm import Session
from webauthn.helpers import bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from .models import User, WebAuthnChallenge, WebAuthnCredential, utcnow

CHALLENGE_SECONDS = 300
MAX_NAME = 64


def _now():
    return utcnow().replace(tzinfo=None)


def config() -> tuple[str, list[str], str]:
    rp_id = os.getenv("AUTH_WEBAUTHN_RP_ID", "").strip()
    if not rp_id:
        raise HTTPException(status_code=503, detail="security keys are not configured (auth_webauthn_rp_id)")
    origins = [o.strip() for o in os.getenv("AUTH_WEBAUTHN_ORIGINS", "").split(",") if o.strip()] or [f"https://{rp_id}"]
    return rp_id, origins, os.getenv("AUTH_WEBAUTHN_RP_NAME", "CloudX")


def credentials_of(db: Session, user_id: str) -> list[WebAuthnCredential]:
    return list(db.scalars(select(WebAuthnCredential).where(WebAuthnCredential.user_id == user_id)
                           .order_by(WebAuthnCredential.created_at)))


def has_credentials(db: Session, user_id: str) -> bool:
    return db.scalar(select(WebAuthnCredential.id).where(WebAuthnCredential.user_id == user_id).limit(1)) is not None


def _descriptors(creds) -> list[PublicKeyCredentialDescriptor]:
    return [PublicKeyCredentialDescriptor(id=webauthn.base64url_to_bytes(c.credential_id)) for c in creds]


def _store_challenge(db: Session, user: User, purpose: str, challenge: bytes, data: dict | None = None) -> str:
    db.execute(delete(WebAuthnChallenge).where(WebAuthnChallenge.expires_at < _now()))
    row = WebAuthnChallenge(user_id=user.id, purpose=purpose, challenge=bytes_to_base64url(challenge),
                            data=json.dumps(data) if data is not None else None,
                            expires_at=_now() + timedelta(seconds=CHALLENGE_SECONDS))
    db.add(row)
    db.commit()
    return row.id


def _take_challenge(db: Session, challenge_id: str, purpose: str, user_id: str | None = None) -> WebAuthnChallenge:
    """The pending challenge, deleted at once: a second attempt with it is refused whatever the first one gave."""
    row = db.get(WebAuthnChallenge, challenge_id) if isinstance(challenge_id, str) else None
    if row is None or row.purpose != purpose or (user_id is not None and row.user_id != user_id):
        raise HTTPException(status_code=400, detail="unknown or used challenge")
    db.delete(row)
    db.commit()
    if row.expires_at <= _now():
        raise HTTPException(status_code=400, detail="challenge expired")
    return row


def begin_registration(db: Session, user: User) -> dict:
    rp_id, _, rp_name = config()
    options = webauthn.generate_registration_options(
        rp_id=rp_id, rp_name=rp_name, user_id=user.id.encode(), user_name=user.username,
        exclude_credentials=_descriptors(credentials_of(db, user.id)),
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.DISCOURAGED, user_verification=UserVerificationRequirement.PREFERRED),
    )
    challenge_id = _store_challenge(db, user, "register", options.challenge)
    return {"challenge_id": challenge_id, "options": json.loads(webauthn.options_to_json(options))}


def finish_registration(db: Session, user: User, challenge_id: str, credential: dict, name: str) -> WebAuthnCredential:
    rp_id, origins, _ = config()
    row = _take_challenge(db, challenge_id, "register", user.id)
    try:
        verified = webauthn.verify_registration_response(
            credential=credential, expected_challenge=webauthn.base64url_to_bytes(row.challenge),
            expected_rp_id=rp_id, expected_origin=origins)
    except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"registration refused: {exc}") from None
    cid = bytes_to_base64url(verified.credential_id)
    if db.scalar(select(WebAuthnCredential.id).where(WebAuthnCredential.credential_id == cid)):
        raise HTTPException(status_code=409, detail="this security key is already registered")
    cred = WebAuthnCredential(user_id=user.id, credential_id=cid, public_key=bytes_to_base64url(verified.credential_public_key),
                              sign_count=verified.sign_count, name=(name or "security key")[:MAX_NAME])
    db.add(cred)
    db.commit()
    db.refresh(cred)
    return cred


def begin_login(db: Session, user: User, scope: dict) -> dict:
    rp_id, _, _ = config()
    creds = credentials_of(db, user.id)
    if not creds:
        raise HTTPException(status_code=400, detail="no security key is registered for this user")
    options = webauthn.generate_authentication_options(rp_id=rp_id, allow_credentials=_descriptors(creds),
                                                       user_verification=UserVerificationRequirement.PREFERRED)
    challenge_id = _store_challenge(db, user, "login", options.challenge, scope)
    return {"challenge_id": challenge_id, "options": json.loads(webauthn.options_to_json(options))}


def finish_login(db: Session, challenge_id: str, credential: dict) -> tuple[User, dict]:
    """The user and the scope asked for at begin_login, once the key signed the challenge."""
    rp_id, origins, _ = config()
    row = _take_challenge(db, challenge_id, "login")
    cid = credential.get("id") if isinstance(credential, dict) else None
    cred = db.scalar(select(WebAuthnCredential).where(WebAuthnCredential.credential_id == cid,
                                                      WebAuthnCredential.user_id == row.user_id)) if isinstance(cid, str) else None
    if cred is None:
        raise HTTPException(status_code=400, detail="unknown security key")
    try:
        verified = webauthn.verify_authentication_response(
            credential=credential, expected_challenge=webauthn.base64url_to_bytes(row.challenge), expected_rp_id=rp_id,
            expected_origin=origins, credential_public_key=webauthn.base64url_to_bytes(cred.public_key),
            credential_current_sign_count=cred.sign_count)
    except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=f"security key refused: {exc}") from None
    cred.sign_count = verified.new_sign_count
    cred.last_used_at = _now()
    db.commit()
    return db.get(User, row.user_id), json.loads(row.data or "{}")


def remove_all(db: Session, user_id: str) -> None:
    db.execute(delete(WebAuthnCredential).where(WebAuthnCredential.user_id == user_id))
    db.execute(delete(WebAuthnChallenge).where(WebAuthnChallenge.user_id == user_id))
