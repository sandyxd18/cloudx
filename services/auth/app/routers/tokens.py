from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select

from .. import mfa, webauthn_mfa
from ..config import TOKEN_EXPIRE_H
from ..db import DB
from ..deps import CurrentUser
from ..models import AccessKey, Domain, Group, GroupMember, Project, RevokedToken, RoleAssignment, User, utcnow
from ..schemas import LoginIn, SwitchProjectIn
from ..serializers import _project_to_dict, _user_to_dict
from ..tokens import _build_catalog, _create_token, _verify_password, project_role

router = APIRouter()


def _member_projects(db, user: User) -> set[str]:
    """Home project + projects of the user's groups + projects with an explicit role assignment."""
    ids = {user.project_id} if user.project_id else set()
    ids.update(db.scalars(
        select(Group.project_id).join(GroupMember, Group.id == GroupMember.group_id).where(GroupMember.user_id == user.id)
    ).all())
    ids.update(db.scalars(select(RoleAssignment.project_id).where(RoleAssignment.user_id == user.id)).all())
    return ids  # cross-domain projects are refused by _check_domain

def _check_domain(db, user: User, proj: Project | None = None) -> None:
    d = db.get(Domain, user.domain_id)
    if d and not d.enabled:
        raise HTTPException(status_code=403, detail="domain disabled")
    if proj is not None and user.role != "admin" and proj.domain_id != user.domain_id:
        raise HTTPException(status_code=403, detail="project belongs to another domain")


# ── Auth / Tokens ──────────────────────────────────────────────────────────────
@router.post("/auth/tokens", status_code=201)
def login(payload: LoginIn, db: DB):
    """Authenticate with username + password (and the second factor of a user with MFA), return a token."""
    user = _password_user(db, payload)
    if mfa.has_second_factor(db, user):   # the password alone is not enough; access keys and application credentials do not come through here
        mfa.verify(db, user, payload.totp)
    return _issue(db, user, payload)


class WebAuthnLoginFinishIn(BaseModel):
    challenge_id: str
    credential: dict


@router.post("/auth/tokens/webauthn/begin")
def webauthn_login_begin(payload: LoginIn, db: DB):
    """First half of a login with a security key: the password, then options for navigator.credentials.get()."""
    user = _password_user(db, payload)
    scope = payload.model_dump(include={"project", "domain", "scope"}, mode="json")
    return webauthn_mfa.begin_login(db, user, scope)


@router.post("/auth/tokens/webauthn/finish", status_code=201)
def webauthn_login_finish(payload: WebAuthnLoginFinishIn, db: DB):
    """Second half: the key's answer to the challenge of .../begin (within 5 minutes, once) gives the token."""
    user, scope = webauthn_mfa.finish_login(db, payload.challenge_id, payload.credential)
    if user is None or not user.enabled:
        raise HTTPException(status_code=403, detail="user disabled")
    _check_domain(db, user)
    return _issue(db, user, LoginIn(username=user.username, password="", **scope))


def _password_user(db, payload: LoginIn) -> User:
    """The user whose password this is (enabled, domain enabled). No second factor checked here."""
    q = select(User).where(User.username == payload.username)
    if payload.domain:
        dom = db.get(Domain, payload.domain) or db.scalar(select(Domain).where(Domain.name == payload.domain))
        q = q.where(User.domain_id == (dom.id if dom else payload.domain))
    # usernames are unique per domain: the password decides between same-named users
    ok = [u for u in db.scalars(q.limit(5)).all() if _verify_password(payload.password, u.password_hash)]
    if len(ok) > 1:
        raise HTTPException(status_code=409, detail="username exists in several domains; pass domain")
    user = ok[0] if ok else None
    if not user:
        raise HTTPException(status_code=401, detail="invalid credentials")
    if not user.enabled:
        raise HTTPException(status_code=403, detail="user disabled")
    _check_domain(db, user)
    return user


def _issue(db, user: User, payload: LoginIn, mfa_satisfied: bool = False) -> dict:
    """The token for the scope in `payload`, once the user is authenticated. `mfa_satisfied`: the login itself counts
    as the second factor (SSO through a provider trusted for MFA), so mfa_required gives no enrolment token."""
    scope = payload.scope
    wanted_project = payload.project
    if scope is not None:
        if sum([bool(scope.project), bool(scope.domain), scope.system]) != 1:
            raise HTTPException(status_code=400, detail="scope needs exactly one of project, domain, system")
        if scope.project:
            if payload.project and payload.project != scope.project:
                raise HTTPException(status_code=400, detail="project and scope.project differ")
            wanted_project = scope.project
        elif payload.project:
            raise HTTPException(status_code=400, detail="project cannot be combined with domain or system scope")
        elif scope.domain:
            return _domain_scoped_login(db, user, scope.domain)
        elif user.role != "admin":
            raise HTTPException(status_code=403, detail="system scope requires the admin role")

    target_project_id = user.project_id
    if wanted_project:
        req_proj = db.get(Project, wanted_project) or db.scalar(
            select(Project).where(Project.name == wanted_project).order_by(Project.domain_id != user.domain_id).limit(1)
        )  # own domain first, so a cross-domain name still gives the 403 from _check_domain
        if not req_proj or not req_proj.enabled:
            raise HTTPException(status_code=404, detail="project not found or disabled")
        _check_domain(db, user, req_proj)
        if user.role != "admin" and user.project_id != req_proj.id:
            if req_proj.id not in _member_projects(db, user):
                raise HTTPException(status_code=403, detail="you are not a member of that project")
        target_project_id = req_proj.id

    proj = db.get(Project, target_project_id)
    if not proj or not proj.enabled:
        raise HTTPException(status_code=403, detail="project disabled")

    system = scope is not None and scope.system
    if not mfa_satisfied and not mfa.has_second_factor(db, user) and mfa.required_in(
            db, None if system else proj, user.domain_id if system else None):
        return _enrolment_login(db, user, proj)

    orig_project = user.project_id
    user.project_id = target_project_id
    if system:
        token = _create_token(user, scope_type="system", project_name=proj.name, role="admin")
    else:
        token = _create_token(user, project_name=proj.name, role=project_role(db, user, proj.id))
    user.project_id = orig_project

    out = {
        "token": token,
        "expires_in": TOKEN_EXPIRE_H * 3600,
        "user":    _user_to_dict(user),
        "project": _project_to_dict(proj),
        "catalog": _build_catalog(db),
    }
    if system:
        out["scope"] = {"type": "system", "domain_id": user.domain_id or "default"}
    return out


def _domain_scoped_login(db, user: User, ref: str) -> dict:
    """Token for a whole domain: its own domain for a domain admin, any domain for an admin. No project."""
    dom = db.get(Domain, ref) or db.scalar(select(Domain).where(Domain.name == ref))
    if user.role != "admin" and not (user.is_domain_admin and dom is not None and dom.id == user.domain_id):
        # same answer for unknown and foreign domains, so a domain admin cannot probe other domains
        raise HTTPException(status_code=403, detail="domain scope requires domain admin of that domain")
    if dom is None:
        raise HTTPException(status_code=404, detail="domain not found")
    if not dom.enabled:
        raise HTTPException(status_code=403, detail="domain disabled")
    if not mfa.has_second_factor(db, user) and mfa.required_in(db, domain_id=dom.id):
        return _enrolment_login(db, user, None, domain_id=dom.id)
    token = _create_token(user, scope_type="domain", project_id="", domain_id=dom.id)
    return {
        "token": token,
        "expires_in": TOKEN_EXPIRE_H * 3600,
        "user": _user_to_dict(user),
        "scope": {"type": "domain", "domain_id": dom.id},
        "catalog": _build_catalog(db),
    }


def _enrolment_login(db, user: User, proj: Project | None, domain_id: str | None = None) -> dict:
    """mfa_required where the user logs in and no second factor yet: a 15-minute token that can only set one up."""
    expires = utcnow().replace(tzinfo=None) + timedelta(seconds=mfa.ENROLMENT_SECONDS)
    if proj is not None:
        token = _create_token(user, project_id=proj.id, project_name=proj.name, role=project_role(db, user, proj.id),
                              expires_at=expires, mfa_enrolment=True)
    else:
        token = _create_token(user, scope_type="domain", project_id="", domain_id=domain_id, expires_at=expires,
                              mfa_enrolment=True)
    out = {"token": token, "expires_in": mfa.ENROLMENT_SECONDS, "mfa_enrolment_required": True,
           "user": _user_to_dict(user), "catalog": []}
    if proj is not None:
        out["project"] = _project_to_dict(proj)
    return out


@router.post("/auth/tokens/access-key", status_code=201)
def login_with_access_key(
    request: Request,
    db: DB,
):
    """Authenticate with access_key_id + secret_access_key, return JWT token."""
    key_id  = request.headers.get("X-Access-Key-Id", "")
    secret  = request.headers.get("X-Secret-Access-Key", "")
    if not key_id or not secret:
        raise HTTPException(status_code=400, detail="X-Access-Key-Id and X-Secret-Access-Key headers required")
    ak = db.scalar(select(AccessKey).where(AccessKey.access_key_id == key_id))
    if not ak or not ak.enabled:
        raise HTTPException(status_code=401, detail="invalid access key")
    if not _verify_password(secret, ak.secret_key_hash):
        raise HTTPException(status_code=401, detail="invalid credentials")
    user = db.get(User, ak.user_id)
    if not user or not user.enabled:
        raise HTTPException(status_code=403, detail="user disabled")
    proj = db.get(Project, ak.project_id)
    if not proj or not proj.enabled:
        raise HTTPException(status_code=403, detail="project disabled")
    _check_domain(db, user, proj)
    orig_project = user.project_id
    user.project_id = proj.id
    token = _create_token(user, project_name=proj.name, role=project_role(db, user, proj.id))
    user.project_id = orig_project
    return {"token": token, "expires_in": TOKEN_EXPIRE_H * 3600}


@router.get("/auth/tokens/validate")
def validate_token(current: CurrentUser):
    """Internal: validate a token and return its claims."""
    return current


@router.delete("/auth/tokens/current", status_code=204)
def logout(current: CurrentUser, db: DB):
    """Revoke the current token (logout)."""
    jti = current.get("jti", "")
    exp_ts = current.get("exp", 0)
    exp_dt = datetime.fromtimestamp(exp_ts, tz=timezone.utc).replace(tzinfo=None)
    if jti:
        db.merge(RevokedToken(jti=jti, expires_at=exp_dt))
        db.commit()


@router.post("/session/switch-project")
def switch_project(payload: SwitchProjectIn, current: CurrentUser, db: DB):
    """Re-issue a token for a different project (user must be a member or admin)."""
    user = db.get(User, current["sub"])
    if not user:
        raise HTTPException(status_code=404, detail="user not found")
    proj = db.get(Project, payload.project_id) or db.scalar(
        select(Project).where(Project.name == payload.project_id).order_by(Project.domain_id != user.domain_id).limit(1)
    )
    if not proj or not proj.enabled:
        raise HTTPException(status_code=404, detail="project not found or disabled")
    _check_domain(db, user, proj)
    # Admin can switch to any project; regular users can only switch to their assigned projects
    if current.get("role") != "admin":
        if proj.id not in _member_projects(db, user):
            raise HTTPException(status_code=403, detail="you are not a member of that project")
    if not mfa.has_second_factor(db, user) and mfa.required_in(db, proj):
        raise HTTPException(status_code=403, detail="that project requires a second factor; set one up and log in again")
    # Temporarily set the user's active project for token generation
    orig_project = user.project_id
    user.project_id = proj.id
    token = _create_token(user, project_name=proj.name, role=project_role(db, user, proj.id))
    user.project_id = orig_project  # don't persist the change
    return {
        "token": token,
        "expires_in": TOKEN_EXPIRE_H * 3600,
        "user": _user_to_dict(user),
        "project": _project_to_dict(proj),
    }
