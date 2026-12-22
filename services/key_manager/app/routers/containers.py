"""Secret containers of a project: a bundle of secrets with a name each (docs/key-manager.md)."""
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from shared import policy
from shared.domain import visible_projects
from sqlalchemy import select

from .. import acl
from ..access import container_or_404, secret_or_404
from ..db import DB
from ..models import SecretContainer
from ..schemas import ContainerIn, ContainerOut

router = APIRouter()

Caller = lambda action: Annotated[dict, Depends(policy.require(action))]   # noqa: E731

# type -> (names that must be there, every name that may be there); a generic container takes any names
LAYOUTS = {
    "generic": (set(), None),
    "rsa": ({"public_key", "private_key"}, {"public_key", "private_key", "private_key_passphrase"}),
    "certificate": ({"certificate"}, {"certificate", "private_key", "private_key_passphrase", "intermediates"}),
}


def container_out(container: SecretContainer) -> ContainerOut:
    return ContainerOut(
        id=container.id, name=container.name, container_type=container.container_type,
        secret_refs=json.loads(container.secret_refs_json), creator_id=container.creator_id, project_id=container.project_id,
        created_at=container.created_at, updated_at=container.updated_at,
    )


def check_refs(db, user: dict, container_type: str, refs: list) -> None:
    if container_type not in LAYOUTS:
        raise HTTPException(status_code=400, detail=f"container_type must be one of {', '.join(LAYOUTS)}")
    required, allowed = LAYOUTS[container_type]
    named = [r for r in refs if not isinstance(r, str)]
    if container_type != "generic" and len(named) != len(refs):
        raise HTTPException(status_code=400, detail=f"a {container_type} container needs named references ({{name, secret_id}})")
    names = [r.name for r in named if r.name]
    if len(names) != len(set(names)):
        raise HTTPException(status_code=400, detail="a name is used twice")
    if missing := required - set(names):
        raise HTTPException(status_code=400, detail=f"a {container_type} container needs {', '.join(sorted(missing))}")
    if allowed is not None and (extra := set(names) - allowed):
        raise HTTPException(status_code=400, detail=f"a {container_type} container takes only {', '.join(sorted(allowed))}, not {', '.join(sorted(extra))}")
    for ref in refs:
        secret_id = ref if isinstance(ref, str) else ref.secret_id
        try:
            secret_or_404(db, user, secret_id, write=False)   # a secret shared with the caller may go in a container
        except HTTPException:
            raise HTTPException(status_code=400, detail=f"secret {secret_id} does not exist or is not yours to read") from None


@router.post("/containers", response_model=ContainerOut, status_code=201)
def create_container(payload: ContainerIn, db: DB, user: Caller("key-manager:container:create")):
    check_refs(db, user, payload.container_type, payload.secret_refs)
    container = SecretContainer(
        name=payload.name, container_type=payload.container_type, project_id=user.get("project_id", "default"),
        creator_id=user.get("sub"),
        secret_refs_json=json.dumps([r if isinstance(r, str) else r.model_dump() for r in payload.secret_refs]),
    )
    db.add(container)
    db.commit()
    db.refresh(container)
    return container_out(container)


@router.get("/containers", response_model=list[ContainerOut])
def list_containers(db: DB, user: Caller("key-manager:container:list"), name: str | None = None,
                    type: str | None = None, limit: Annotated[int, Query(ge=1, le=1000)] = 100,
                    offset: Annotated[int, Query(ge=0)] = 0):
    stmt = select(SecretContainer)
    if (ids := visible_projects(user)) is not None:
        stmt = stmt.where(SecretContainer.project_id.in_(ids))
    if name is not None:
        stmt = stmt.where(SecretContainer.name == name)
    if type is not None:
        stmt = stmt.where(SecretContainer.container_type == type)
    rows = db.scalars(stmt.order_by(SecretContainer.created_at, SecretContainer.id)).all()
    acls = acl.load_all(db, "container")
    return [container_out(c) for c in [c for c in rows if acl.may_read(user, c, acls.get(c.id))][offset:offset + limit]]


@router.get("/containers/{container_id}", response_model=ContainerOut)
def get_container(container_id: str, db: DB, user: Caller("key-manager:container:show")):
    return container_out(container_or_404(db, user, container_id, write=False))


@router.delete("/containers/{container_id}", status_code=204)
def delete_container(container_id: str, db: DB, user: Caller("key-manager:container:delete"), force: bool = False):
    container = container_or_404(db, user, container_id)
    acl.guard_delete(db, user, "container", container.id, force)
    acl.forget(db, "container", container.id)
    db.delete(container)
    db.commit()
    return Response(status_code=204)
