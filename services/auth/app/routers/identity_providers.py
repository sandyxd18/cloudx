"""Identity providers (OpenID Connect) and their group mappings. An admin registers a provider for a domain;
the admin or that domain's admin maps the provider's groups to projects of the domain (member or reader)."""
import json
import re
from typing import Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, select, update

from .. import mfa_keys
from ..db import DB
from ..deps import CurrentUser, gate, in_scope, scope_domain
from ..lookups import _get_project_by_ref
from ..models import Domain, IdentityProvider, IdpMapping, SsoRequest, User

router = APIRouter()

_NAME = r"^[a-z0-9][a-z0-9_.-]{0,62}$"


def _url(value: str, what: str) -> str:
    if not re.match(r"^https?://[^\s/#?]+[^\s#]*$", value or ""):
        raise ValueError(f"{what} must be an http(s) URL without a fragment")
    return value


class IdpIn(BaseModel):
    name: str = Field(..., pattern=_NAME)
    display_name: str | None = Field(None, max_length=128)
    domain: str
    issuer: str = Field(..., max_length=512)
    discovery_url: str | None = Field(None, max_length=512)
    client_id: str = Field(..., min_length=1, max_length=255)
    client_secret: str = Field(..., min_length=1, max_length=4096)
    scopes: str = Field("openid profile email", max_length=255)
    username_claim: str = Field("preferred_username", max_length=64)
    groups_claim: str = Field("groups", max_length=64)
    redirect_uris: list[str] = Field(..., min_length=1, max_length=20)
    mfa_trusted: bool = False
    enabled: bool = True

    _issuer = field_validator("issuer")(lambda v: _url(v, "issuer"))
    _discovery = field_validator("discovery_url")(lambda v: v if v is None else _url(v, "discovery_url"))
    _redirects = field_validator("redirect_uris")(lambda v: [_url(u, "redirect uri") for u in v])
    _scopes = field_validator("scopes")(lambda v: v if "openid" in v.split() else (_ for _ in ()).throw(ValueError("scopes must include openid")))


class IdpUpdate(BaseModel):
    display_name: str | None = Field(None, max_length=128)
    issuer: str | None = Field(None, max_length=512)
    discovery_url: str | None = Field(None, max_length=512)
    client_id: str | None = Field(None, min_length=1, max_length=255)
    client_secret: str | None = Field(None, min_length=1, max_length=4096)
    scopes: str | None = Field(None, max_length=255)
    username_claim: str | None = Field(None, max_length=64)
    groups_claim: str | None = Field(None, max_length=64)
    redirect_uris: list[str] | None = Field(None, min_length=1, max_length=20)
    mfa_trusted: bool | None = None
    enabled: bool | None = None

    _issuer = field_validator("issuer")(lambda v: v if v is None else _url(v, "issuer"))
    _discovery = field_validator("discovery_url")(lambda v: v if v is None else _url(v, "discovery_url"))
    _redirects = field_validator("redirect_uris")(lambda v: v if v is None else [_url(u, "redirect uri") for u in v])


class MappingIn(BaseModel):
    group: str = Field(..., min_length=1, max_length=255)
    project: str
    role: Literal["member", "reader"]   # never admin: a project admin role is cloud-wide admin in auth-api


def idp_to_dict(idp: IdentityProvider) -> dict:
    return {"id": idp.id, "name": idp.name, "display_name": idp.display_name, "domain_id": idp.domain_id, "protocol": idp.protocol,
            "issuer": idp.issuer, "discovery_url": idp.discovery_url, "client_id": idp.client_id, "scopes": idp.scopes,
            "username_claim": idp.username_claim, "groups_claim": idp.groups_claim,
            "redirect_uris": json.loads(idp.redirect_uris or "[]"), "mfa_trusted": bool(idp.mfa_trusted),
            "enabled": bool(idp.enabled), "created_at": idp.created_at.isoformat() if idp.created_at else None}


def _mapping_to_dict(m: IdpMapping) -> dict:
    return {"id": m.id, "idp_id": m.idp_id, "group": m.group, "project_id": m.project_id, "role": m.role}


def _scoped_idp(db, ref: str, current: dict) -> IdentityProvider:
    idp = db.scalar(select(IdentityProvider).where(IdentityProvider.name == ref)) or db.get(IdentityProvider, ref)
    if idp is None or not in_scope(current, idp.domain_id):
        raise HTTPException(status_code=404, detail="identity provider not found")
    return idp


@router.get("/identity-providers", dependencies=[gate("identity:idp:list")])
def list_idps(current: CurrentUser, db: DB):
    q = select(IdentityProvider).order_by(IdentityProvider.name)
    if scope_domain(current) is not None:
        q = q.where(IdentityProvider.domain_id == scope_domain(current))
    return {"items": [idp_to_dict(i) for i in db.scalars(q).all()]}


@router.post("/identity-providers", status_code=201, dependencies=[gate("identity:idp:create")])
def create_idp(payload: IdpIn, db: DB):
    dom = db.get(Domain, payload.domain) or db.scalar(select(Domain).where(Domain.name == payload.domain))
    if dom is None:
        raise HTTPException(status_code=404, detail="domain not found")
    if db.scalar(select(IdentityProvider).where(IdentityProvider.name == payload.name)) is not None:
        raise HTTPException(status_code=409, detail="an identity provider with that name exists")
    secret_id = mfa_keys.store_value(db, "auth-idp", f"idp-{payload.name}", payload.client_secret)
    idp = IdentityProvider(name=payload.name, display_name=payload.display_name, domain_id=dom.id, protocol="oidc",
                           issuer=payload.issuer, discovery_url=payload.discovery_url, client_id=payload.client_id,
                           client_secret_id=secret_id, scopes=payload.scopes, username_claim=payload.username_claim,
                           groups_claim=payload.groups_claim, redirect_uris=json.dumps(payload.redirect_uris),
                           mfa_trusted=payload.mfa_trusted, enabled=payload.enabled)
    db.add(idp)
    db.commit()
    db.refresh(idp)
    return idp_to_dict(idp)


@router.get("/identity-providers/{ref}", dependencies=[gate("identity:idp:list")])
def show_idp(ref: str, current: CurrentUser, db: DB):
    return idp_to_dict(_scoped_idp(db, ref, current))


@router.patch("/identity-providers/{ref}", dependencies=[gate("identity:idp:update")])
def update_idp(ref: str, payload: IdpUpdate, current: CurrentUser, db: DB):
    idp = _scoped_idp(db, ref, current)
    fields = payload.model_dump(exclude_unset=True)
    if fields.get("scopes") is not None and "openid" not in fields["scopes"].split():
        raise HTTPException(status_code=422, detail="scopes must include openid")
    old_secret = None
    if fields.get("client_secret"):
        old_secret = idp.client_secret_id
        idp.client_secret_id = mfa_keys.store_value(db, "auth-idp", f"idp-{idp.name}", fields.pop("client_secret"))
    fields.pop("client_secret", None)
    if "redirect_uris" in fields:
        fields["redirect_uris"] = json.dumps(fields["redirect_uris"])
    for key, value in fields.items():
        if value is not None or key == "discovery_url":
            setattr(idp, key, value)
    db.commit()
    db.refresh(idp)
    if old_secret:
        mfa_keys.delete(db, old_secret)
    return idp_to_dict(idp)


@router.delete("/identity-providers/{ref}", status_code=204, dependencies=[gate("identity:idp:delete")])
def delete_idp(ref: str, current: CurrentUser, db: DB):
    """The provider goes with its mappings and pending logins; its users stay (for the audit trail) but are disabled."""
    idp = _scoped_idp(db, ref, current)
    secret_id = idp.client_secret_id
    db.execute(update(User).where(User.idp_id == idp.id).values(enabled=False, idp_id=None))
    db.execute(delete(IdpMapping).where(IdpMapping.idp_id == idp.id))
    db.execute(delete(SsoRequest).where(SsoRequest.idp_id == idp.id))
    db.delete(idp)
    db.commit()
    mfa_keys.delete(db, secret_id)
    return Response(status_code=204)


@router.get("/identity-providers/{ref}/mappings", dependencies=[gate("identity:idp:list")])
def list_mappings(ref: str, current: CurrentUser, db: DB):
    idp = _scoped_idp(db, ref, current)
    rows = db.scalars(select(IdpMapping).where(IdpMapping.idp_id == idp.id).order_by(IdpMapping.created_at, IdpMapping.id)).all()
    return {"items": [_mapping_to_dict(m) for m in rows]}


@router.post("/identity-providers/{ref}/mappings", status_code=201, dependencies=[gate("identity:idp:mapping-create")])
def create_mapping(ref: str, payload: MappingIn, current: CurrentUser, db: DB):
    idp = _scoped_idp(db, ref, current)
    proj = _get_project_by_ref(db, payload.project, idp.domain_id)
    if proj.domain_id != idp.domain_id:
        raise HTTPException(status_code=400, detail="the project is not in the identity provider's domain")
    if db.scalar(select(IdpMapping).where(IdpMapping.idp_id == idp.id, IdpMapping.group == payload.group,
                                          IdpMapping.project_id == proj.id)) is not None:
        raise HTTPException(status_code=409, detail="that group is already mapped to that project")
    m = IdpMapping(idp_id=idp.id, group=payload.group, project_id=proj.id, role=payload.role)
    db.add(m)
    db.commit()
    db.refresh(m)
    return _mapping_to_dict(m)


@router.delete("/identity-providers/{ref}/mappings/{mapping_id}", status_code=204,
               dependencies=[gate("identity:idp:mapping-delete")])
def delete_mapping(ref: str, mapping_id: str, current: CurrentUser, db: DB):
    idp = _scoped_idp(db, ref, current)
    m = db.get(IdpMapping, mapping_id)
    if m is None or m.idp_id != idp.id:
        raise HTTPException(status_code=404, detail="mapping not found")
    db.delete(m)
    db.commit()
    return Response(status_code=204)
