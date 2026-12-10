"""TOTP second factor. A user enrols (POST /auth/mfa/totp), confirms with one code (which switches it on and shows the
recovery codes once) and can switch it off with a code. An admin can reset it for a user who lost both."""
import base64
import json

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from .. import mfa, mfa_keys, totp
from ..db import DB
from ..deps import CurrentUser, DomainAdminUser, scope_domain
from ..lookups import _get_user_by_ref, _scoped_user
from ..models import User

router = APIRouter()


class CodeIn(BaseModel):
    code: str


def _me(db, current: dict) -> User:
    user = db.get(User, current.get("sub"))
    if not user:
        raise HTTPException(status_code=404, detail="user not found")
    return user


@router.get("/auth/mfa")
def mfa_status(current: CurrentUser, db: DB):
    user = _me(db, current)
    return {"enabled": bool(user.mfa_enabled), "recovery_codes_left": len(json.loads(user.mfa_recovery or "[]"))}


@router.post("/auth/mfa/totp", status_code=201)
def enrol(current: CurrentUser, db: DB):
    """Make a secret for the caller. MFA stays off until /confirm; calling this again before that replaces the secret."""
    user = _me(db, current)
    if user.mfa_enabled:
        raise HTTPException(status_code=409, detail="mfa is already on; switch it off first")
    old = user.mfa_secret_id
    secret_id = mfa_keys.create(db, user.project_id, f"mfa-{user.username}")
    user.mfa_secret_id = secret_id
    db.commit()
    mfa_keys.delete(db, old)
    key = mfa_keys.read(db, secret_id)
    return {"secret": base64.b32encode(key).decode().rstrip("="), "uri": totp.uri(key, user.username), "digits": totp.DIGITS,
            "period": totp.STEP_SECONDS}


@router.post("/auth/mfa/totp/confirm")
def confirm(payload: CodeIn, current: CurrentUser, db: DB):
    """One right code from the app switches MFA on; the recovery codes are returned here and never again."""
    user = _me(db, current)
    if user.mfa_enabled or not user.mfa_secret_id:
        raise HTTPException(status_code=409, detail="no enrolment is waiting for a code")
    step = totp.verify(mfa_keys.read(db, user.mfa_secret_id), payload.code)
    if step is None:
        raise HTTPException(status_code=401, detail="invalid mfa code")
    codes = totp.new_recovery_codes()
    user.mfa_enabled = True
    user.mfa_last_step = step
    user.mfa_failures = 0
    user.mfa_recovery = json.dumps([totp.hash_recovery(c) for c in codes])
    db.commit()
    return {"recovery_codes": codes}


@router.post("/auth/mfa/totp/disable", status_code=204)
def disable(payload: CodeIn, current: CurrentUser, db: DB):
    """Switch MFA off for the caller, with a current code or a recovery code."""
    user = _me(db, current)
    if not user.mfa_enabled:
        raise HTTPException(status_code=409, detail="mfa is not on")
    mfa.verify(db, user, payload.code)
    if mfa.required_for_token(db, current) and not _other_factor(db, user):
        raise HTTPException(status_code=409, detail="mfa is required here; add another factor before you switch this one off")
    mfa.reset(db, user)
    return Response(status_code=204)


@router.delete("/users/{ref}/mfa", status_code=204)
def reset_user_mfa(ref: str, current: DomainAdminUser, db: DB):
    """An admin (a domain admin for the users of the own domain) switches MFA off for a user who lost the app and the codes."""
    user = _scoped_user(db, ref, current) if current.get("domain_admin") else _get_user_by_ref(db, ref, scope_domain(current))
    mfa.reset(db, user)
    return Response(status_code=204)


def _other_factor(db, user: User) -> bool:
    """Whether the user keeps a second factor once TOTP is off (a security key)."""
    return False
