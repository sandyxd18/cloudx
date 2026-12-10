"""Who an SSO login is and what it gets: pending logins (state / device request), users made on first login,
group mappings turned into role assignments on every login, and the token."""
import json
import re
import secrets
from datetime import timedelta

from fastapi import HTTPException
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from . import mfa
from .models import Domain, IdentityProvider, IdpMapping, Project, RoleAssignment, SsoRequest, User, utcnow
from .schemas import LoginIn
from .tokens import ROLE_RANK

REQUEST_SECONDS = 600
NO_PASSWORD = "!sso"   # not a bcrypt hash: no password ever matches it
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}$")


def _now():
    return utcnow().replace(tzinfo=None)


def redirect_uris(idp: IdentityProvider) -> list[str]:
    try:
        return list(json.loads(idp.redirect_uris or "[]"))
    except ValueError:
        return []


def enabled_idp(db: Session, ref: str) -> IdentityProvider:
    idp = db.scalar(select(IdentityProvider).where(IdentityProvider.name == ref)) or db.get(IdentityProvider, ref)
    if idp is None or not idp.enabled:
        raise HTTPException(status_code=404, detail="identity provider not found")
    dom = db.get(Domain, idp.domain_id)
    if dom is not None and not dom.enabled:
        raise HTTPException(status_code=403, detail="domain disabled")
    return idp


def new_request(db: Session, idp: IdentityProvider, kind: str, **fields) -> SsoRequest:
    db.execute(delete(SsoRequest).where(SsoRequest.expires_at < _now()))   # old ones go on the way
    req = SsoRequest(id=secrets.token_urlsafe(32), idp_id=idp.id, kind=kind,
                     expires_at=_now() + timedelta(seconds=int(fields.pop("expires_in", REQUEST_SECONDS))), **fields)
    db.add(req)
    db.commit()
    return req


def find_request(db: Session, request_id: str, kind: str | tuple[str, ...]) -> SsoRequest:
    kinds = (kind,) if isinstance(kind, str) else kind
    req = db.get(SsoRequest, request_id) if request_id else None
    if req is None or req.kind not in kinds:
        raise HTTPException(status_code=400, detail="unknown or used login request")
    if req.expires_at < _now():
        db.delete(req)
        db.commit()
        raise HTTPException(status_code=400, detail="the login request has expired; start again")
    return req


def _groups(idp: IdentityProvider, claims: dict) -> set[str]:
    value = claims.get(idp.groups_claim)
    if isinstance(value, str):
        return {value}
    return {g for g in value if isinstance(g, str)} if isinstance(value, list) else set()


def _matched(db: Session, idp: IdentityProvider, claims: dict) -> list[tuple[str, str]]:
    """(project_id, role) for each project the user's groups map to, in mapping order; the best role per project."""
    groups = _groups(idp, claims)
    rows = db.scalars(select(IdpMapping).where(IdpMapping.idp_id == idp.id).order_by(IdpMapping.created_at, IdpMapping.id)).all()
    out: dict[str, str] = {}
    for m in rows:
        if m.group == "*" or m.group in groups:
            proj = db.get(Project, m.project_id)
            if proj is None or not proj.enabled or proj.domain_id != idp.domain_id:
                continue
            if m.project_id not in out or ROLE_RANK[m.role] > ROLE_RANK[out[m.project_id]]:
                out[m.project_id] = m.role
    return list(out.items())


def _free_email(db: Session, wanted, idp: IdentityProvider, subject: str, user: User | None) -> str:
    if isinstance(wanted, str) and _EMAIL.match(wanted):
        holder = db.scalar(select(User).where(User.email == wanted))
        if holder is None or (user is not None and holder.id == user.id):
            return wanted
    if user is not None:
        return user.email
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", subject)[:64]
    return f"{safe}@{idp.name}.sso.invalid"


def _user(db: Session, idp: IdentityProvider, claims: dict, home: str, home_role: str) -> User:
    subject = claims["sub"]
    user = db.scalar(select(User).where(User.idp_id == idp.id, User.idp_subject == subject))
    if user is None:
        name = claims.get(idp.username_claim)
        username = name if isinstance(name, str) and name.strip() else subject
        username = username.strip()[:255]
        if db.scalar(select(User).where(User.domain_id == idp.domain_id, User.username == username)) is not None:
            raise HTTPException(status_code=409, detail=f"a user named {username!r} already exists in the domain")
        user = User(username=username, email=_free_email(db, claims.get("email"), idp, subject, None), password_hash=NO_PASSWORD,
                    project_id=home, role=home_role, domain_id=idp.domain_id, idp_id=idp.id, idp_subject=subject)
        db.add(user)
        db.flush()
    else:
        if not user.enabled:
            raise HTTPException(status_code=403, detail="user disabled")
        user.email = _free_email(db, claims.get("email"), idp, subject, user)
        user.project_id, user.role = home, home_role
    return user


def login(db: Session, idp: IdentityProvider, claims: dict, project: str | None) -> dict:
    """The token answer for a checked id_token: the user (made on first login), their mapped roles, the chosen project."""
    from .routers.tokens import _issue   # the same path as a password login (scopes, catalog, answer shape)

    matched = _matched(db, idp, claims)
    if not matched:
        raise HTTPException(status_code=403, detail="no project mapping of this identity provider matches your groups")
    target = matched[0][0]
    if project:
        by_ref = {pid: pid for pid, _ in matched}
        by_ref.update({db.get(Project, pid).name: pid for pid, _ in matched})
        if project not in by_ref:
            raise HTTPException(status_code=403, detail="your groups do not map to that project")
        target = by_ref[project]
    proj = db.get(Project, target)
    if mfa.required_in(db, proj) and not idp.mfa_trusted:
        raise HTTPException(status_code=403, detail="mfa is required in this project and this identity provider is not trusted for it")

    user = _user(db, idp, claims, matched[0][0], matched[0][1])
    db.execute(delete(RoleAssignment).where(RoleAssignment.user_id == user.id))
    db.add_all([RoleAssignment(user_id=user.id, project_id=pid, role=role) for pid, role in matched])
    db.commit()
    db.refresh(user)
    return _issue(db, user, LoginIn(username=user.username, password="", project=target), mfa_satisfied=True)
