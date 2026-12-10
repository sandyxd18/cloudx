"""
cloudx shared auth middleware
==============================
Drop this file into each service's app/ directory (via Dockerfile COPY).

Usage in a FastAPI service:

    from app.auth_middleware import require_auth, require_admin, OptionalAuth, CurrentUser, AdminUser

    @app.get("/resource")
    def list_resource(current: CurrentUser, db: DB):
        # current["project_id"] is the authenticated project
        ...

Authentication methods (checked in order):
  1. Authorization: Bearer <jwt>
  2. X-Auth-Token: <jwt>
  3. X-Access-Key-Id + X-Secret-Access-Key  →  calls auth-api to exchange for token
"""

import inspect
import json
import logging
import os
import time
from typing import Annotated

import requests
from fastapi import Depends, HTTPException, Request
from jose import JWTError, jwt

from shared import domain_scope, fernet_tokens
from shared.internal import CALLER_CLAIMS_HEADER, CALLER_CLAIMS_KEYS, CALLER_CLAIMS_MAX_BYTES, token_matches

domain_scope.install()   # no row with project_id "" is ever written by a service that authenticates users

log = logging.getLogger("cloudx-auth")

AUTH_API_URL = os.getenv("AUTH_API_URL", "http://auth-api:8000")
SECRET_KEY   = os.environ["AUTH_SECRET_KEY"]
ALGORITHM    = "HS256"

_OPEN_PATHS = {"/health", "/metrics", "/openapi.json", "/docs", "/redoc"}


def _extract_token(request: Request) -> str | None:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:].strip()
    token = request.headers.get("X-Auth-Token", "").strip()
    if token:
        return token
    return None


def _exchange_access_key(request: Request) -> str | None:
    """Exchange access key headers for a JWT by calling auth-api."""
    key_id = request.headers.get("X-Access-Key-Id", "")
    secret = request.headers.get("X-Secret-Access-Key", "")
    if not key_id or not secret:
        return None
    try:
        resp = requests.post(
            f"{AUTH_API_URL}/auth/tokens/access-key",
            headers={"X-Access-Key-Id": key_id, "X-Secret-Access-Key": secret},
            timeout=5,
        )
        if resp.status_code == 201:
            return resp.json().get("token")
    except Exception as exc:
        log.warning("access-key exchange with auth-api failed: %s", exc)
    return None


_REVOKE_TTL = 30
_ok_jti: dict[str, float] = {}  # jti -> until when "not revoked" is trusted


def _check_revoked(token: str, claims: dict) -> None:
    """Logout only writes to auth-api, so ask it (cached 30s) whether this token was revoked.

    ponytail: fails open if auth-api is unreachable (an auth outage must not take every API down);
    revocation latency is up to _REVOKE_TTL seconds. REVOCATION_CHECK=false skips it.
    """
    jti = claims.get("jti")
    if not jti or os.getenv("REVOCATION_CHECK", "true").lower() == "false":
        return
    now = time.time()
    if _ok_jti.get(jti, 0) > now:
        return
    try:
        r = requests.get(f"{AUTH_API_URL}/auth/tokens/validate", headers={"Authorization": f"Bearer {token}"}, timeout=3)
    except requests.RequestException as exc:
        log.warning("revocation check skipped, auth-api unreachable: %s", exc)
        return
    if r.status_code == 401:
        raise HTTPException(status_code=401, detail="token has been revoked")
    if r.status_code < 400:
        if len(_ok_jti) > 4096:
            _ok_jti.clear()
        _ok_jti[jti] = now + _REVOKE_TTL


def _decode_jwt(token: str) -> dict:
    """A JWT, or a Fernet token when auth-api issues those (token_format = fernet; keys in AUTH_FERNET_KEY_REPOSITORY)."""
    try:
        if fernet_tokens.is_fernet(token):
            claims = fernet_tokens.decode(token)
        else:
            claims = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except (JWTError, ValueError) as e:
        raise HTTPException(status_code=401, detail=f"invalid token: {e}")
    _check_revoked(token, claims)
    return claims


READ_ONLY_METHODS = {"GET", "HEAD", "OPTIONS"}


def check_reader(claims: dict, request: Request) -> dict:
    """`reader` role (OpenStack's read-only role): may call safe methods only. Logout stays allowed."""
    if claims.get("role") == "reader" and request.method not in READ_ONLY_METHODS \
            and not request.url.path.startswith("/auth/tokens"):
        raise HTTPException(status_code=403, detail="reader role is read-only")
    return claims


def require_auth(request: Request) -> dict:
    """FastAPI dependency — returns JWT payload dict."""
    token = _extract_token(request)
    if not token:
        token = _exchange_access_key(request)
    if not token:
        raise HTTPException(status_code=401, detail="authentication required: provide X-Auth-Token or access key headers")
    claims = check_reader(_decode_jwt(token), request)
    if claims.get("mfa_enrolment"):   # auth-api's enrolment token: it can only set up a second factor there
        raise HTTPException(status_code=403, detail="mfa enrolment required: set up a second factor (an authenticator app or a security key), then log in again")
    # Domain-scoped tokens carry no project: accepted for reading, changing and deleting, but not for creating
    # (see shared.domain_scope). ACCEPT_DOMAIN_SCOPE=false refuses them; =true (billing) leaves creating to the service.
    if claims.get("scope_type") == "domain":
        accept = os.getenv("ACCEPT_DOMAIN_SCOPE", "").lower()
        if accept in ("0", "false", "no"):
            raise HTTPException(status_code=403, detail="project-scoped token required")
        if accept not in ("1", "true", "yes"):
            domain_scope.refuse_create(request)
    return claims


def require_admin(current: dict = Depends(require_auth)) -> dict:
    if current.get("role") != "admin":
        raise HTTPException(status_code=403, detail="admin role required")
    return current


def _internal_token_matches(request: Request, token: str) -> bool:
    """Constant-time compare of X-Internal-Token with `token`, on bytes: a non-ASCII header is a mismatch, not a TypeError."""
    return token_matches(request.headers.get("X-Internal-Token", ""), token)


def is_service_call(request: Request) -> bool:
    """Whether the request carries INTERNAL_TOKEN: a service is calling, for itself or on behalf of a user (X-Caller-Claims)."""
    token = os.getenv("INTERNAL_TOKEN", "")
    return bool(token) and _internal_token_matches(request, token)


def require_internal(request: Request) -> None:
    """Service-to-service routes (/internal/*): `X-Internal-Token: $INTERNAL_TOKEN`, or an admin JWT.

    ponytail: with INTERNAL_TOKEN unset the routes stay open (legacy installs); the installer generates one.
    """
    token = os.getenv("INTERNAL_TOKEN", "")
    if not token or _internal_token_matches(request, token):
        return
    require_admin(require_auth(request))


def require_user_or_internal(request: Request) -> dict:
    """User JWT, or a service holding INTERNAL_TOKEN. Unlike require_internal, never open.

    A holder of the internal token is the synthetic admin, unless it states its caller's identity in X-Caller-Claims
    (see shared.internal.on_behalf_headers): one valid header is the identity, an invalid or repeated one is a 401.
    The header is read only when INTERNAL_TOKEN is set and X-Internal-Token matches it (see _stated_caller). The claims
    are trusted as given: the sender must have authenticated `current` through require_auth first, and the receiver
    does not repeat check_reader, the domain-scope or the revocation checks.
    """
    token = os.getenv("INTERNAL_TOKEN", "")
    if token and _internal_token_matches(request, token):
        stated = _stated_caller(request)
        if stated is _NOT_STATED:
            return {
                "sub": "internal",
                "username": "admin",
                "project_id": "admin",
                "project_name": "admin",
                "role": "admin",
                "roles": ["admin"],
                "scope_type": "system",
                "jti": "internal",
            }
        if stated is None:
            raise HTTPException(status_code=401, detail="invalid caller identity")
        return stated
    auth_func = getattr(getattr(request, "app", None), "dependency_overrides", {}).get(require_auth, require_auth)
    if len(inspect.signature(auth_func).parameters) > 0:
        return auth_func(request)
    return auth_func()


def require_admin_or_internal(request: Request) -> dict:
    """Admin JWT, or a service holding INTERNAL_TOKEN. Never open, unlike require_internal."""
    return require_admin(require_user_or_internal(request))


def optional_auth(request: Request) -> dict | None:
    """Returns payload if authenticated, None otherwise. For endpoints that work either way."""
    try:
        return require_auth(request)
    except HTTPException:
        return None


_CLAIM_STR_KEYS = ("sub", "username", "project_id", "domain_id", "scope_type")  # str, or absent/None


def _caller_from_claims_header(raw: str) -> dict | None:
    """Validate an X-Caller-Claims value (as Starlette decodes it, latin-1): the caller's claims, or None when invalid.

    Strict on purpose: the claims become the identity image-api authorises. Only the kept keys survive; `role` is a
    required non-empty str, `roles` a list of str, `domain_admin` a real bool (not "true", not 1), the other keys str.
    The 2048-byte limit is on the raw value and the JSON must be UTF-8 and an object. A null optional key is dropped,
    so it reads like an absent one (visible_projects falls back to "default" for an absent domain_id).
    """
    try:
        data = raw.encode("latin-1")  # Starlette decodes header bytes as latin-1: this gives the wire bytes back
        if len(data) > CALLER_CLAIMS_MAX_BYTES:
            return None
        claims = json.loads(data.decode("utf-8"))  # strict UTF-8
    except (UnicodeError, ValueError, RecursionError):
        return None
    if not isinstance(claims, dict):
        return None
    out = {k: claims[k] for k in CALLER_CLAIMS_KEYS if k in claims}
    if not isinstance(out.get("role"), str) or not out["role"]:
        return None
    if any(out.get(k) is not None and not isinstance(out[k], str) for k in _CLAIM_STR_KEYS):
        return None
    if "roles" in out and not (isinstance(out["roles"], list) and all(isinstance(r, str) for r in out["roles"])):
        return None
    if "domain_admin" in out and not isinstance(out["domain_admin"], bool):
        return None
    if out.get("domain_admin") and not out.get("domain_id"):  # a domain admin of no domain: fail closed, as a JWT does
        return None
    return {k: v for k, v in out.items() if v is not None}


_NOT_STATED = object()  # no X-Caller-Claims header: the caller did not state an identity


def _stated_caller(request: Request):
    """The identity a holder of the internal token states in X-Caller-Claims; call only once the token has matched.

    Returns _NOT_STATED when the header is absent, the validated claims when exactly one valid header is present, and
    None when it is invalid or repeated. The one place the rule lives: require_user_or_internal raises on None,
    optional_user_or_internal answers None.
    """
    values = request.headers.getlist(CALLER_CLAIMS_HEADER)
    if not values:
        return _NOT_STATED
    return _caller_from_claims_header(values[0]) if len(values) == 1 else None


def optional_user_or_internal(request: Request) -> dict | None:
    """The caller's claims (user JWT, the claims a holder of the internal token states, or the synthetic admin), or None.

    Never raises 401: whatever require_user_or_internal refuses (including an invalid or repeated X-Caller-Claims)
    is None here, never the synthetic admin. The trust rules are those of require_user_or_internal.
    """
    try:
        return require_user_or_internal(request)
    except HTTPException:
        return None


CurrentUser  = Annotated[dict, Depends(require_auth)]
AdminUser    = Annotated[dict, Depends(require_admin)]
OptionalAuth = Annotated[dict | None, Depends(optional_auth)]
OptionalUserOrInternal = Annotated[dict | None, Depends(optional_user_or_internal)]
UserOrInternal = Annotated[dict, Depends(require_user_or_internal)]
AdminOrInternal = Annotated[dict, Depends(require_admin_or_internal)]
InternalAuth = Depends(require_internal)  # `dependencies=[InternalAuth]` on /internal routes
