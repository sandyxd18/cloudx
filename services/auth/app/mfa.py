"""The second factor of a login: check a TOTP code or a recovery code, count failures, lock after too many."""
import json
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import Session

from . import mfa_keys, totp, webauthn_mfa
from .models import Domain, Project, User, utcnow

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
        raise HTTPException(status_code=401, detail="mfa_required",
                            headers={"X-Cloudx-MFA": "required", "X-Cloudx-MFA-Methods": ",".join(methods(db, user))})
    if _locked(user):
        raise HTTPException(status_code=429, detail="too many wrong codes; try again later")

    recovery = json.loads(user.mfa_recovery or "[]")
    hashed = totp.hash_recovery(given)
    if hashed in recovery:
        recovery.remove(hashed)
        user.mfa_recovery = json.dumps(recovery)
        _passed(db, user)
        return

    step = totp.verify(mfa_keys.read(db, user.mfa_secret_id), given, last_step=user.mfa_last_step) if user.mfa_enabled else None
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


def methods(db: Session, user: User) -> list[str]:
    """The second factors the user can answer with: totp, webauthn, recovery."""
    out = ["totp"] if user.mfa_enabled else []
    if webauthn_mfa.has_credentials(db, user.id):
        out.append("webauthn")
    if json.loads(user.mfa_recovery or "[]"):
        out.append("recovery")
    return out


def reset(db: Session, user: User) -> None:
    """Switch every second factor off for `user` (an admin's reset): TOTP, security keys, recovery codes."""
    webauthn_mfa.remove_all(db, user.id)
    reset_totp(db, user)


def reset_totp(db: Session, user: User) -> None:
    """Switch TOTP off and delete its secret in key-manager. The recovery codes stay while a security key does."""
    secret_id = user.mfa_secret_id
    user.mfa_enabled = False
    user.mfa_secret_id = user.mfa_last_step = user.mfa_locked_until = None
    if not webauthn_mfa.has_credentials(db, user.id):
        user.mfa_recovery = None
    user.mfa_failures = 0
    db.commit()
    mfa_keys.delete(db, secret_id)


# ── mfa_required on a domain or a project ─────────────────────────────────────

ENROLMENT_SECONDS = 900
ENROLMENT_REFUSED = "mfa enrolment required: set up a second factor (an authenticator app or a security key), then log in again"
# what a token issued for enrolment may call on auth-api (method, path or path prefix ending in /)
ENROLMENT_ROUTES = (
    ("GET", "/auth/mfa"), ("POST", "/auth/mfa/totp"), ("POST", "/auth/mfa/totp/confirm"),
    ("POST", "/auth/mfa/webauthn/register/"), ("GET", "/auth/mfa/webauthn/credentials"),
    ("DELETE", "/auth/tokens/current"), ("GET", "/auth/tokens/validate"),
)


def enrolment_may(method: str, path: str) -> bool:
    return any(method == m and (path == p or (p.endswith("/") and path.startswith(p))) for m, p in ENROLMENT_ROUTES)


def has_second_factor(db: Session, user: User) -> bool:
    return bool(user.mfa_enabled) or webauthn_mfa.has_credentials(db, user.id)


def required_in(db: Session, project: Project | None = None, domain_id: str | None = None) -> bool:
    """Whether a login into `project` (or into the domain `domain_id`) needs a second factor."""
    if project is not None:
        if project.mfa_required:
            return True
        domain_id = project.domain_id
    d = db.get(Domain, domain_id) if domain_id else None
    return bool(d and d.mfa_required)


def required_for_token(db: Session, token: dict) -> bool:
    """mfa_required where `token` acts: its project, or its domain for a domain- or system-scoped token."""
    project = db.get(Project, token.get("project_id")) if token.get("project_id") else None
    return required_in(db, project, token.get("domain_id"))
