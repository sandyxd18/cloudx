"""SSO login routes (no token needed): the provider list for the login page, the browser login (OpenID Connect:
authorization code with PKCE; SAML: AuthnRequest, the answer POSTed to the dashboard's ACS and checked here, then a
one-time code), and the CLI login (device code, OpenID Connect only)."""
import hashlib
import hmac
import json
import secrets
from datetime import timedelta

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from .. import oidc, saml, sso
from ..db import DB
from ..models import Domain, IdentityProvider

router = APIRouter()


class AuthorizeIn(BaseModel):
    redirect_uri: str = Field(..., max_length=1024)
    acs_url: str | None = Field(None, max_length=1024)   # SAML: where the provider POSTs its answer
    project: str | None = Field(None, max_length=255)


class AcsIn(BaseModel):
    saml_response: str = Field(..., min_length=1, max_length=512 * 1024)
    relay_state: str = Field(..., max_length=128)
    acs_url: str = Field(..., max_length=1024)


class CallbackIn(BaseModel):
    state: str = Field(..., max_length=128)
    code: str = Field(..., max_length=4096)
    redirect_uri: str = Field(..., max_length=1024)


class DeviceIn(BaseModel):
    project: str | None = Field(None, max_length=255)


class DeviceTokenIn(BaseModel):
    request_id: str = Field(..., max_length=128)


@router.get("/auth/sso/providers")
def providers(db: DB):
    rows = db.scalars(select(IdentityProvider).where(IdentityProvider.enabled.is_(True)).order_by(IdentityProvider.name)).all()
    out = []
    for idp in rows:
        dom = db.get(Domain, idp.domain_id)
        if dom is not None and dom.enabled:
            out.append({"name": idp.name, "display_name": idp.display_name or idp.name, "protocol": idp.protocol, "domain": dom.name})
    return {"items": out}


def _code_hash(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


@router.get("/auth/sso/{name}/saml/metadata")
def saml_metadata(name: str, db: DB):
    idp = sso.enabled_idp(db, name)
    if idp.protocol != "saml":
        raise HTTPException(status_code=404, detail="not a SAML identity provider")
    return Response(saml.sp_metadata(idp), media_type="application/samlmetadata+xml")


@router.post("/auth/sso/{name}/authorize")
def authorize(name: str, payload: AuthorizeIn, db: DB):
    idp = sso.enabled_idp(db, name)
    if idp.protocol == "saml":
        if not payload.acs_url or payload.acs_url not in sso.redirect_uris(idp):
            raise HTTPException(status_code=400, detail="acs_url is not registered for this identity provider")
        req = sso.new_request(db, idp, "saml", redirect_uri=payload.acs_url, project=payload.project)
        try:
            url, request_id = saml.authorization_url(idp, req.id, payload.acs_url)
        except HTTPException:
            db.delete(req)
            db.commit()
            raise
        req.nonce = request_id
        db.commit()
        return {"authorization_url": url, "state": req.id, "expires_in": sso.REQUEST_SECONDS}
    if payload.redirect_uri not in sso.redirect_uris(idp):
        raise HTTPException(status_code=400, detail="redirect_uri is not registered for this identity provider")
    verifier, nonce = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
    oidc.metadata(idp)   # a provider that cannot be reached is a 502 now, not after the browser went there
    req = sso.new_request(db, idp, "code", code_verifier=verifier, nonce=nonce, redirect_uri=payload.redirect_uri,
                          project=payload.project)
    return {"authorization_url": oidc.authorization_url(idp, req.id, nonce, verifier, payload.redirect_uri),
            "state": req.id, "expires_in": sso.REQUEST_SECONDS}


@router.post("/auth/sso/saml/acs")
def saml_acs(payload: AcsIn, db: DB):
    """The provider's answer, as the dashboard received it: checked here, kept on the pending login with a one-time
    code; the dashboard then sends the browser to its callback, where the state cookie proves it is the same browser."""
    req = sso.find_request(db, payload.relay_state, "saml")
    if req.claims is not None:
        raise HTTPException(status_code=400, detail="this login was already answered")
    if payload.acs_url != req.redirect_uri:
        raise HTTPException(status_code=400, detail="acs_url differs from the one the login started with")
    idp = db.get(IdentityProvider, req.idp_id)
    if idp is None or not idp.enabled:
        raise HTTPException(status_code=404, detail="identity provider not found")
    try:
        checked = saml.claims(idp, payload.saml_response, req.nonce or "", req.redirect_uri)
    except HTTPException:
        db.delete(req)   # a refused answer ends the login
        db.commit()
        raise
    code = secrets.token_urlsafe(32)
    req.claims, req.code_verifier = json.dumps(checked), _code_hash(code)
    db.commit()
    return {"state": req.id, "code": code}


@router.post("/auth/sso/callback", status_code=201)
def callback(payload: CallbackIn, db: DB):
    req = sso.find_request(db, payload.state, ("code", "saml"))
    idp, verifier, nonce, redirect, project = db.get(IdentityProvider, req.idp_id), req.code_verifier, req.nonce, req.redirect_uri, req.project
    kind, kept = req.kind, req.claims
    db.delete(req)   # once, whatever happens next
    db.commit()
    if kind == "saml":
        if kept is None or not verifier or not hmac.compare_digest(_code_hash(payload.code), verifier):
            raise HTTPException(status_code=400, detail="unknown or used login request")
        if idp is None or not idp.enabled:
            raise HTTPException(status_code=404, detail="identity provider not found")
        return sso.login(db, idp, json.loads(kept), project)
    if payload.redirect_uri != redirect:
        raise HTTPException(status_code=400, detail="redirect_uri differs from the one the login started with")
    if idp is None or not idp.enabled:
        raise HTTPException(status_code=404, detail="identity provider not found")
    tokens = oidc.exchange_code(db, idp, payload.code, verifier, redirect)
    return sso.login(db, idp, oidc.id_claims(idp, tokens, nonce), project)


@router.post("/auth/sso/{name}/device")
def device_start(name: str, payload: DeviceIn, db: DB):
    idp = sso.enabled_idp(db, name)
    if idp.protocol != "oidc":
        raise HTTPException(status_code=400, detail="the CLI login needs an OpenID Connect provider; this one is SAML")
    verifier = secrets.token_urlsafe(48)
    body = oidc.start_device(db, idp, verifier)
    interval = max(int(body.get("interval") or 5), 1)
    expires = min(int(body.get("expires_in") or sso.REQUEST_SECONDS), 1800)
    req = sso.new_request(db, idp, "device", device_code=body["device_code"], code_verifier=verifier, interval=interval,
                          project=payload.project, expires_in=expires)
    out = {"request_id": req.id, "user_code": body["user_code"], "verification_uri": body["verification_uri"],
           "interval": interval, "expires_in": expires}
    if body.get("verification_uri_complete"):
        out["verification_uri_complete"] = body["verification_uri_complete"]
    return out


@router.post("/auth/sso/device/token", status_code=201)
def device_token(payload: DeviceTokenIn, db: DB):
    req = sso.find_request(db, payload.request_id, "device")
    now = sso._now()
    if req.next_poll_at and now < req.next_poll_at:
        raise HTTPException(status_code=400, detail="slow_down")
    idp = db.get(IdentityProvider, req.idp_id)
    if idp is None or not idp.enabled:
        raise HTTPException(status_code=404, detail="identity provider not found")
    try:
        tokens = oidc.poll_device(db, idp, req.device_code, req.code_verifier or "")
    except oidc.DevicePending as pending:
        if pending.final:
            db.delete(req)
        else:
            if pending.error == "slow_down":
                req.interval = (req.interval or 5) + 5
            req.next_poll_at = now + timedelta(seconds=max((req.interval or 5) - 1, 1))
        db.commit()
        raise HTTPException(status_code=400, detail=pending.error)
    project = req.project
    db.delete(req)
    db.commit()
    return sso.login(db, idp, oidc.id_claims(idp, tokens), project)
