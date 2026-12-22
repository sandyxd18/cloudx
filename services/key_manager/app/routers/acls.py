"""Read ACLs of secrets and containers: GET shows, PUT replaces, POST changes what it names, DELETE goes back to the project default."""
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from shared import policy

from .. import acl
from ..access import container_or_404, secret_or_404
from ..db import DB
from ..models import Acl
from ..schemas import AclIn, AclOut, AclPatchIn, AclRead

router = APIRouter()

Caller = lambda action: Annotated[dict, Depends(policy.require(action))]   # noqa: E731


def _manager(user: dict, entity):
    if not acl.is_manager(user, entity):
        raise HTTPException(status_code=403, detail="only the creator or an admin sets the ACL")
    return entity


def _out(row: Acl | None) -> AclOut:
    return AclOut(read=AclRead(users=acl.users(row), project_access=True if row is None else row.project_access))


def _show(db, entity_type: str, entity) -> AclOut:
    return _out(acl.load(db, entity_type, entity.id))


def _set(db, entity_type: str, entity, users: list[str] | None, project_access: bool | None) -> AclOut:
    """None keeps what is there (POST); PUT gives both."""
    row = acl.load(db, entity_type, entity.id)
    if row is None:
        row = Acl(entity_type=entity_type, entity_id=entity.id, operation="read", project_access=True, users_json="[]")
        db.add(row)
    if users is not None:
        row.users_json = json.dumps(users)
    if project_access is not None:
        row.project_access = project_access
    db.commit()
    return _out(row)


def _forget(db, entity_type: str, entity) -> Response:
    if row := acl.load(db, entity_type, entity.id):
        db.delete(row)
        db.commit()
    return Response(status_code=204)


# ── secrets ───────────────────────────────────────────────────────────────────

@router.get("/secrets/{secret_id}/acl", response_model=AclOut, response_model_by_alias=True)
def show_secret_acl(secret_id: str, db: DB, user: Caller("key-manager:acl:show")):
    return _show(db, "secret", _manager(user, secret_or_404(db, user, secret_id)))


@router.put("/secrets/{secret_id}/acl", response_model=AclOut, response_model_by_alias=True)
def replace_secret_acl(secret_id: str, body: AclIn, db: DB, user: Caller("key-manager:acl:set")):
    secret = _manager(user, secret_or_404(db, user, secret_id))
    return _set(db, "secret", secret, body.read.users, body.read.project_access)


@router.post("/secrets/{secret_id}/acl", response_model=AclOut, response_model_by_alias=True)
def change_secret_acl(secret_id: str, body: AclPatchIn, db: DB, user: Caller("key-manager:acl:set")):
    secret = _manager(user, secret_or_404(db, user, secret_id))
    return _set(db, "secret", secret, body.read.users, body.read.project_access)


@router.delete("/secrets/{secret_id}/acl", status_code=204)
def delete_secret_acl(secret_id: str, db: DB, user: Caller("key-manager:acl:delete")):
    return _forget(db, "secret", _manager(user, secret_or_404(db, user, secret_id)))


# ── containers ────────────────────────────────────────────────────────────────

@router.get("/containers/{container_id}/acl", response_model=AclOut, response_model_by_alias=True)
def show_container_acl(container_id: str, db: DB, user: Caller("key-manager:acl:show")):
    return _show(db, "container", _manager(user, container_or_404(db, user, container_id)))


@router.put("/containers/{container_id}/acl", response_model=AclOut, response_model_by_alias=True)
def replace_container_acl(container_id: str, body: AclIn, db: DB, user: Caller("key-manager:acl:set")):
    container = _manager(user, container_or_404(db, user, container_id))
    return _set(db, "container", container, body.read.users, body.read.project_access)


@router.post("/containers/{container_id}/acl", response_model=AclOut, response_model_by_alias=True)
def change_container_acl(container_id: str, body: AclPatchIn, db: DB, user: Caller("key-manager:acl:set")):
    container = _manager(user, container_or_404(db, user, container_id))
    return _set(db, "container", container, body.read.users, body.read.project_access)


@router.delete("/containers/{container_id}/acl", status_code=204)
def delete_container_acl(container_id: str, db: DB, user: Caller("key-manager:acl:delete")):
    return _forget(db, "container", _manager(user, container_or_404(db, user, container_id)))
