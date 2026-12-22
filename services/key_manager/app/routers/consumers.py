"""Consumers: the resources that use a secret or a container. Registering is open to whoever may read it."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from shared import policy
from sqlalchemy import select

from .. import acl
from ..access import container_or_404, secret_or_404
from ..db import DB
from ..models import Consumer
from ..schemas import ConsumerIn, ConsumerKey, ConsumerOut

router = APIRouter()

Caller = lambda action: Annotated[dict, Depends(policy.require(action))]   # noqa: E731


def _list(db, entity_type: str, entity) -> list[Consumer]:
    return list(db.scalars(select(Consumer).where(Consumer.entity_type == entity_type, Consumer.entity_id == entity.id).order_by(Consumer.created_at, Consumer.id)))


def _find(db, entity_type: str, entity, key) -> Consumer | None:
    return db.scalar(select(Consumer).where(
        Consumer.entity_type == entity_type, Consumer.entity_id == entity.id, Consumer.service == key.service,
        Consumer.resource_type == key.resource_type, Consumer.resource_id == key.resource_id))


def _add(db, user: dict, entity_type: str, entity, body: ConsumerIn, response: Response) -> Consumer:
    if (found := _find(db, entity_type, entity, body)) is not None:
        response.status_code = 200   # the same use again is the same consumer
        return found
    if acl.count_consumers(db, entity_type, entity.id) >= acl.MAX_CONSUMERS:
        raise HTTPException(status_code=409, detail=f"a {entity_type} has at most {acl.MAX_CONSUMERS} consumers")
    consumer = Consumer(entity_type=entity_type, entity_id=entity.id, creator_id=user.get("sub"), **body.model_dump())
    db.add(consumer)
    db.commit()
    db.refresh(consumer)
    return consumer


def _remove(db, entity_type: str, entity, key: ConsumerKey) -> Response:
    if (found := _find(db, entity_type, entity, key)) is None:
        raise HTTPException(status_code=404, detail="consumer not found")
    db.delete(found)
    db.commit()
    return Response(status_code=204)


@router.post("/secrets/{secret_id}/consumers", response_model=ConsumerOut, status_code=201)
def add_secret_consumer(secret_id: str, body: ConsumerIn, response: Response, db: DB, user: Caller("key-manager:consumer:create")):
    return _add(db, user, "secret", secret_or_404(db, user, secret_id, write=False), body, response)


@router.get("/secrets/{secret_id}/consumers", response_model=list[ConsumerOut])
def list_secret_consumers(secret_id: str, db: DB, user: Caller("key-manager:consumer:list")):
    return _list(db, "secret", secret_or_404(db, user, secret_id, write=False))


@router.delete("/secrets/{secret_id}/consumers", status_code=204)
def remove_secret_consumer(secret_id: str, body: ConsumerKey, db: DB, user: Caller("key-manager:consumer:delete")):
    return _remove(db, "secret", secret_or_404(db, user, secret_id, write=False), body)


@router.post("/containers/{container_id}/consumers", response_model=ConsumerOut, status_code=201)
def add_container_consumer(container_id: str, body: ConsumerIn, response: Response, db: DB, user: Caller("key-manager:consumer:create")):
    return _add(db, user, "container", container_or_404(db, user, container_id, write=False), body, response)


@router.get("/containers/{container_id}/consumers", response_model=list[ConsumerOut])
def list_container_consumers(container_id: str, db: DB, user: Caller("key-manager:consumer:list")):
    return _list(db, "container", container_or_404(db, user, container_id, write=False))


@router.delete("/containers/{container_id}/consumers", status_code=204)
def remove_container_consumer(container_id: str, body: ConsumerKey, db: DB, user: Caller("key-manager:consumer:delete")):
    return _remove(db, "container", container_or_404(db, user, container_id, write=False), body)
