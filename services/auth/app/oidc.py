"""The OpenID Connect side of SSO: discovery, the authorization URL, code and device-code exchanges, id_token checks.

auth-api is the OIDC client (confidential: the client secret is a key-manager secret and never leaves auth-api).
Every answer of the provider is checked here; sso.py decides who the user is and what they get."""
import base64
import hashlib
import time
import urllib.parse

import requests
from fastapi import HTTPException
from jose import jwk, jwt
from jose.exceptions import JOSEError
from sqlalchemy.orm import Session

from . import mfa_keys
from .models import IdentityProvider

TIMEOUT = 10
CACHE_SECONDS = 300
LEEWAY = 60  # seconds of clock skew allowed on exp/iat
# Asymmetric only: an HS* token would be checked with the client secret, "none" with nothing.
ALGORITHMS = ("RS256", "RS384", "RS512", "ES256", "ES384", "ES512", "PS256", "PS384", "PS512")
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"

_metadata: dict[str, tuple[float, dict]] = {}
_jwks: dict[str, tuple[float, dict]] = {}
_monotonic = time.monotonic


def _http_get(url, **kw):   # tests replace these two; requests itself is shared with key-manager calls
    return requests.get(url, **kw)


def _http_post(url, **kw):
    return requests.post(url, **kw)


class DevicePending(Exception):
    """The provider has no answer yet for a device login (authorization_pending, slow_down) or ended it."""

    def __init__(self, error: str, final: bool = False):
        super().__init__(error)
        self.error, self.final = error, final


def reset() -> None:
    _metadata.clear()
    _jwks.clear()


def pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def _get(url: str) -> dict:
    try:
        r = _http_get(url, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"identity provider unreachable: {exc}") from exc
    if r.status_code != 200:
        raise HTTPException(status_code=502, detail=f"identity provider answered {r.status_code} for {url}")
    try:
        return r.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="identity provider sent no JSON") from exc


def metadata(idp: IdentityProvider) -> dict:
    """The discovery document, cached. Its issuer must be exactly the registered one (no mix-up between providers)."""
    url = (idp.discovery_url or idp.issuer).rstrip("/") + "/.well-known/openid-configuration"
    hit = _metadata.get(url)
    if hit and hit[0] > _monotonic():
        return hit[1]
    doc = _get(url)
    if doc.get("issuer") != idp.issuer:
        raise HTTPException(status_code=502, detail="the provider's discovery document names another issuer")
    for field in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not isinstance(doc.get(field), str):
            raise HTTPException(status_code=502, detail=f"the provider's discovery document has no {field}")
    _metadata[url] = (_monotonic() + CACHE_SECONDS, doc)
    return doc


def _keys(idp: IdentityProvider, refresh: bool = False) -> list[dict]:
    uri = metadata(idp)["jwks_uri"]
    hit = _jwks.get(uri)
    if not refresh and hit and hit[0] > _monotonic():
        return hit[1].get("keys", [])
    doc = _get(uri)
    _jwks[uri] = (_monotonic() + CACHE_SECONDS, doc)
    return doc.get("keys", [])


def authorization_url(idp: IdentityProvider, state: str, nonce: str, verifier: str, redirect_uri: str) -> str:
    query = {"response_type": "code", "client_id": idp.client_id, "redirect_uri": redirect_uri, "scope": idp.scopes,
             "state": state, "nonce": nonce, "code_challenge": pkce_challenge(verifier), "code_challenge_method": "S256"}
    endpoint = metadata(idp)["authorization_endpoint"]
    return endpoint + ("&" if "?" in endpoint else "?") + urllib.parse.urlencode(query)


def _client_auth(db: Session, idp: IdentityProvider) -> tuple[str, str]:
    if not idp.client_secret_id:
        raise HTTPException(status_code=502, detail="the identity provider has no client secret")
    return idp.client_id, mfa_keys.read_value(db, idp.client_secret_id)


def _post(url: str, data: dict, auth: tuple[str, str]):
    try:
        return _http_post(url, data=data, auth=auth, timeout=TIMEOUT)
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"identity provider unreachable: {exc}") from exc


def _error_of(response) -> str:
    try:
        return str(response.json().get("error", ""))
    except (ValueError, AttributeError):
        return ""


def exchange_code(db: Session, idp: IdentityProvider, code: str, verifier: str, redirect_uri: str) -> dict:
    r = _post(metadata(idp)["token_endpoint"], {"grant_type": "authorization_code", "code": code, "code_verifier": verifier,
                                                "redirect_uri": redirect_uri}, _client_auth(db, idp))
    if r.status_code != 200:
        raise HTTPException(status_code=401, detail=f"the identity provider refused the code ({_error_of(r) or r.status_code})")
    return r.json()


def start_device(db: Session, idp: IdentityProvider, verifier: str) -> dict:
    """PKCE here too: Keycloak demands it when the client requires PKCE, and other providers ignore it."""
    endpoint = metadata(idp).get("device_authorization_endpoint")
    if not endpoint:
        raise HTTPException(status_code=400, detail="this identity provider has no device login")
    r = _post(endpoint, {"client_id": idp.client_id, "scope": idp.scopes, "code_challenge": pkce_challenge(verifier),
                         "code_challenge_method": "S256"}, _client_auth(db, idp))
    if r.status_code != 200:
        raise HTTPException(status_code=502, detail=f"the identity provider refused the device login ({_error_of(r) or r.status_code})")
    body = r.json()
    if not body.get("device_code") or not body.get("user_code") or not body.get("verification_uri"):
        raise HTTPException(status_code=502, detail="the identity provider's device answer is incomplete")
    return body


def poll_device(db: Session, idp: IdentityProvider, device_code: str, verifier: str) -> dict:
    r = _post(metadata(idp)["token_endpoint"], {"grant_type": DEVICE_GRANT, "device_code": device_code, "client_id": idp.client_id,
                                                "code_verifier": verifier}, _client_auth(db, idp))
    if r.status_code == 200:
        return r.json()
    error = _error_of(r) or f"http_{r.status_code}"
    raise DevicePending(error, final=error not in ("authorization_pending", "slow_down"))


def id_claims(idp: IdentityProvider, tokens: dict, nonce: str | None = None) -> dict:
    """The claims of the id_token in a token response, once its signature, issuer, audience, times and nonce are right."""
    raw = tokens.get("id_token")
    if not isinstance(raw, str) or not raw:
        raise HTTPException(status_code=401, detail="the identity provider sent no id_token")
    try:
        header = jwt.get_unverified_header(raw)
    except JOSEError as exc:
        raise HTTPException(status_code=401, detail="id_token is not a JWT") from exc
    alg = header.get("alg")
    if alg not in ALGORITHMS:
        raise HTTPException(status_code=401, detail=f"id_token algorithm {alg!r} is not accepted")
    claims = None
    for refresh in (False, True):   # an unknown kid: the provider may have rotated its keys
        keys = [k for k in _keys(idp, refresh) if header.get("kid") in (None, k.get("kid")) and k.get("use", "sig") == "sig"]
        if keys:
            break
    if not keys:
        raise HTTPException(status_code=401, detail="id_token is signed with an unknown key")
    error = "id_token signature is invalid"
    for key in keys:
        try:
            public = jwk.construct(key, key.get("alg") or alg)
            claims = jwt.decode(raw, public, algorithms=[alg], audience=idp.client_id, issuer=idp.issuer,
                                access_token=tokens.get("access_token"), options={"leeway": LEEWAY})
            break
        except jwt.ExpiredSignatureError:
            error = "id_token has expired"
        except jwt.JWTClaimsError as exc:
            error = f"id_token claims are wrong: {exc}"
        except JOSEError:
            continue
    if claims is None:
        raise HTTPException(status_code=401, detail=error)
    aud = claims.get("aud")
    if isinstance(aud, list) and len(aud) > 1 and claims.get("azp") != idp.client_id:
        raise HTTPException(status_code=401, detail="id_token was issued to another client (azp)")
    if nonce is not None and claims.get("nonce") != nonce:
        raise HTTPException(status_code=401, detail="id_token nonce does not match the login")
    if not isinstance(claims.get("sub"), str) or not claims["sub"]:
        raise HTTPException(status_code=401, detail="id_token has no subject")
    return claims
