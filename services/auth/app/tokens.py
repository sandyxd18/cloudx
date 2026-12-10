import os
import secrets
import string
import uuid
from datetime import datetime, timedelta

import bcrypt
from fastapi import HTTPException
from jose import JWTError, jwt
from shared import fernet_tokens
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import ALGORITHM, SECRET_KEY, TOKEN_EXPIRE_H, log
from .models import RoleAssignment, ServiceCatalogEntry, ServiceEndpoint, User, utcnow


# ── Helpers ────────────────────────────────────────────────────────────────────
def _gen_access_key_id() -> str:
    """Generate CLDX-prefixed 20-char access key ID."""
    charset = string.ascii_uppercase + string.digits
    suffix  = "".join(secrets.choice(charset) for _ in range(16))
    return f"CLDX{suffix}"


def _gen_secret_key() -> str:
    """Generate 40-char URL-safe secret access key."""
    return secrets.token_urlsafe(30)


def _hash_password(plain: str) -> str:
    return bcrypt.hashpw(plain.encode(), bcrypt.gensalt()).decode()


def _verify_password(plain: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(plain.encode(), hashed.encode())
    except (ValueError, TypeError, AttributeError):
        return False


def project_role(db: Session, user: User, project_id: str) -> str:
    """Role of the user inside a project: explicit assignment, else the user's default role."""
    a = db.get(RoleAssignment, (user.id, project_id))
    return a.role if a else user.role


ROLE_RANK = {"reader": 0, "member": 1, "admin": 2}


def role_held(db: Session, user: User, project_id: str, role: str) -> bool:
    """A user holds a role in a project when their role there ranks at least as high; an unknown role is never held."""
    wanted = ROLE_RANK.get(role)
    return wanted is not None and ROLE_RANK.get(project_role(db, user, project_id), -1) >= wanted


def _create_token(
    user: User,
    scope_type: str = "project",
    extra_roles: list[str] | None = None,
    project_name: str | None = None,
    role: str | None = None,
    *,
    project_id: str | None = None,
    domain_id: str | None = None,
    trust_id: str | None = None,
    trustee_id: str | None = None,
    domain_admin: bool | None = None,
    expires_at: datetime | None = None,
    mfa_enrolment: bool = False,
) -> str:
    """Create a JWT token.

    Args:
        user: the authenticated user.
        scope_type: 'project' (default) | 'domain' | 'system'.
        extra_roles: additional roles from an Application Credential (overrides user.role).
        project_name: active project name to include in payload.
        role: role in the active project (defaults to user.role).
        project_id: None = user.project_id; "" = a token without a project (domain scope).
        domain_id: None = user.domain_id (or "default").
        domain_admin: None = from the user row (and True for domain scope); False drops the user's domain-admin flag.
        trust_id, trustee_id: set on a token issued from a trust (sub is then the trustor).
        expires_at: naive UTC; the token never lives past it (the default lifetime still applies when that is shorter).
        mfa_enrolment: a token that may only set up a second factor (mfa_required where the user has none).
    """
    jti = str(uuid.uuid4())
    now = utcnow()
    exp = now + timedelta(hours=TOKEN_EXPIRE_H)
    if expires_at is not None:
        exp = min(exp, expires_at)
    payload = {
        "jti":          jti,
        "sub":          user.id,
        "username":     user.username,
        "project_id":   user.project_id if project_id is None else project_id,
        "project_name": project_name or "",
        "role":         (extra_roles[0] if extra_roles else (role or user.role)),
        "roles":        (extra_roles if extra_roles else [role or user.role]),
        "scope_type":   scope_type,
        "domain_id":    domain_id or user.domain_id or "default",
        "domain_admin": scope_type == "domain" or bool(user.is_domain_admin if domain_admin is None else domain_admin),
        "exp":          exp,
        "iat":          now,
    }
    if mfa_enrolment:
        payload["mfa_enrolment"] = True
    if trust_id:
        payload["trust_id"] = trust_id
    if trustee_id:
        payload["trustee_id"] = trustee_id
    if os.getenv("AUTH_TOKEN_FORMAT", "jwt").strip().lower() == "fernet":
        try:
            return fernet_tokens.encode(payload)
        except ValueError as exc:   # no key repository: refuse to log in rather than fall back to another format
            log.error("cannot issue a Fernet token: %s", exc)
            raise HTTPException(status_code=503, detail="token keys are not available") from None
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def _build_catalog(db: Session) -> list:
    """Build service catalog from DB."""
    catalog = []
    services = db.scalars(select(ServiceCatalogEntry).where(ServiceCatalogEntry.enabled == True)).all()
    for svc in services:
        endpoints = db.scalars(
            select(ServiceEndpoint).where(
                ServiceEndpoint.service_id == svc.id,
                ServiceEndpoint.enabled == True,
            )
        ).all()
        catalog.append({
            "id":        svc.id,
            "name":      svc.name,
            "type":      svc.type,
            "endpoints": [
                {"id": ep.id, "interface": ep.interface, "region": ep.region, "url": ep.url}
                for ep in endpoints
            ],
        })
    return catalog


def _decode_token(token: str) -> dict:
    """A JWT or a Fernet token (by its prefix): both are accepted whatever token_format issues now."""
    if fernet_tokens.is_fernet(token):
        try:
            return fernet_tokens.decode(token)
        except ValueError as e:
            raise HTTPException(status_code=401, detail=f"invalid token: {e}") from None
    try:
        return jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError as e:
        raise HTTPException(status_code=401, detail=f"invalid token: {e}")
