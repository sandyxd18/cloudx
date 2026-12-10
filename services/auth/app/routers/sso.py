"""SSO login routes (no token needed): the provider list for the login page, the browser login (authorization code
with PKCE; the dashboard sends the browser to the provider and brings the code back), and the CLI login (device code)."""
import secrets
from datetime import timedelta

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from .. import oidc, sso
from ..db import DB
from ..models import Domain, IdentityProvider

router = APIRouter()


class AuthorizeIn(BaseModel):
    redirect_uri: str = Field(..., max_length=1024)
    project: str | None = Field(None, max_length=255)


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


@router.post("/auth/sso/{name}/authorize")
def authorize(name: str, payload: AuthorizeIn, db: DB):
    idp = sso.enabled_idp(db, name)
    if payload.redirect_uri not in sso.redirect_uris(idp):
        raise HTTPException(status_code=400, detail="redirect_uri is not registered for this identity provider")
    verifier, nonce = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
    oidc.metadata(idp)   # a provider that cannot be reached is a 502 now, not after the browser went there
    req = sso.new_request(db, idp, "code", code_verifier=verifier, nonce=nonce, redirect_uri=payload.redirect_uri,
                          project=payload.project)
    return {"authorization_url": oidc.authorization_url(idp, req.id, nonce, verifier, payload.redirect_uri),
            "state": req.id, "expires_in": sso.REQUEST_SECONDS}


@router.post("/auth/sso/callback", status_code=201)
def callback(payload: CallbackIn, db: DB):
    req = sso.find_request(db, payload.state, "code")
    idp, verifier, nonce, redirect, project = db.get(IdentityProvider, req.idp_id), req.code_verifier, req.nonce, req.redirect_uri, req.project
    db.delete(req)   # once, whatever happens next
    db.commit()
    if payload.redirect_uri != redirect:
        raise HTTPException(status_code=400, detail="redirect_uri differs from the one the login started with")
    if idp is None or not idp.enabled:
        raise HTTPException(status_code=404, detail="identity provider not found")
    tokens = oidc.exchange_code(db, idp, payload.code, verifier, redirect)
    return sso.login(db, idp, oidc.id_claims(idp, tokens, nonce), project)


@router.post("/auth/sso/{name}/device")
def device_start(name: str, payload: DeviceIn, db: DB):
    idp = sso.enabled_idp(db, name)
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
