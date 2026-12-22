"""Secret containers of a project."""
import json

from fastapi import APIRouter, Depends, HTTPException
from shared.auth_middleware import require_auth
from shared.domain import owns, visible_projects
from sqlalchemy import select

from ..db import DB
from ..models import SecretContainer
from ..schemas import ContainerIn, ContainerOut

router = APIRouter()


@router.post("/containers", response_model=ContainerOut, status_code=201)
def create_container(payload: ContainerIn, db: DB, user: dict = Depends(require_auth)):
    project_id = user.get("project_id", "default")
    container = SecretContainer(
        name=payload.name,
        container_type=payload.container_type,
        secret_refs_json=json.dumps(payload.secret_refs),
        project_id=project_id,
    )
    db.add(container)
    db.commit()
    db.refresh(container)
    return ContainerOut(
        id=container.id,
        name=container.name,
        container_type=container.container_type,
        secret_refs=json.loads(container.secret_refs_json),
        project_id=container.project_id,
        created_at=container.created_at,
        updated_at=container.updated_at,
    )


@router.get("/containers", response_model=list[ContainerOut])
def list_containers(db: DB, user: dict = Depends(require_auth)):
    user.get("project_id", "default")
    stmt = select(SecretContainer)
    if (ids := visible_projects(user)) is not None:
        stmt = stmt.where(SecretContainer.project_id.in_(ids))
    containers = db.scalars(stmt).all()
    return [
        ContainerOut(
            id=c.id,
            name=c.name,
            container_type=c.container_type,
            secret_refs=json.loads(c.secret_refs_json),
            project_id=c.project_id,
            created_at=c.created_at,
            updated_at=c.updated_at,
        )
        for c in containers
    ]


@router.get("/containers/{container_id}", response_model=ContainerOut)
def get_container(container_id: str, db: DB, user: dict = Depends(require_auth)):
    container = db.get(SecretContainer, container_id)
    if not container:
        raise HTTPException(status_code=404, detail="Container not found")
    if not owns(user, container.project_id):
        raise HTTPException(status_code=403, detail="Forbidden")

    return ContainerOut(
        id=container.id,
        name=container.name,
        container_type=container.container_type,
        secret_refs=json.loads(container.secret_refs_json),
        project_id=container.project_id,
        created_at=container.created_at,
        updated_at=container.updated_at,
    )


@router.delete("/containers/{container_id}", status_code=204)
def delete_container(container_id: str, db: DB, user: dict = Depends(require_auth)):
    container = db.get(SecretContainer, container_id)
    if not container:
        raise HTTPException(status_code=404, detail="Container not found")
    if not owns(user, container.project_id):
        raise HTTPException(status_code=403, detail="Forbidden")

    db.delete(container)
    db.commit()
