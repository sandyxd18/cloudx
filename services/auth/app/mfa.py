"""The second factor of a login: check a TOTP code or a recovery code, count failures, lock after too many."""
import json
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import Session

from . import mfa_keys, totp
from .models import User, utcnow

MAX_FAILURES = 5
LOCK_MINUTES = 5


def _now() -> datetime:
    return utcnow().replace(tzinfo=None)


def _locked(user: User) -> bool:
    return user.mfa_locked_until is not None and user.mfa_locked_until.replace(tzinfo=None) > _now()


def verify(db: Session, user: User, given: str | None) -> None:
    """Pass when `given` is a current TOTP code (each step works once) or an unused recovery code (it is used up).

    Raises 401 `mfa_required` when there is no code, 401 `invalid mfa code`, 429 while locked, 502 when key-manager cannot
    be reached (a login is then refused: the password alone is never enough for a user with MFA).
    """
    if not given:
        raise HTTPException(status_code=401, detail="mfa_required", headers={"X-Cloudx-MFA": "required"})
    if _locked(user):
        raise HTTPException(status_code=429, detail="too many wrong codes; try again later")

    recovery = json.loads(user.mfa_recovery or "[]")
    hashed = totp.hash_recovery(given)
    if hashed in recovery:
        recovery.remove(hashed)
        user.mfa_recovery = json.dumps(recovery)
        _passed(db, user)
        return

    step = totp.verify(mfa_keys.read(db, user.mfa_secret_id), given, last_step=user.mfa_last_step)
    if step is None:
        user.mfa_failures = (user.mfa_failures or 0) + 1
        if user.mfa_failures >= MAX_FAILURES:
            user.mfa_locked_until = _now() + timedelta(minutes=LOCK_MINUTES)
            user.mfa_failures = 0
        db.commit()   # the count must survive the 401
        raise HTTPException(status_code=401, detail="invalid mfa code")
    user.mfa_last_step = step
    _passed(db, user)


def _passed(db: Session, user: User) -> None:
    user.mfa_failures = 0
    user.mfa_locked_until = None
    db.commit()


def reset(db: Session, user: User) -> None:
    """Switch MFA off for `user` and delete the secret in key-manager."""
    secret_id = user.mfa_secret_id
    user.mfa_enabled = False
    user.mfa_secret_id = user.mfa_recovery = user.mfa_last_step = user.mfa_locked_until = None
    user.mfa_failures = 0
    db.commit()
    mfa_keys.delete(db, secret_id)
