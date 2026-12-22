"""Orders: the service makes the key. A key (symmetric) or an RSA key pair, finished before the answer."""
import json
import secrets as _secrets
from typing import Annotated

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from shared import policy
from shared.domain import visible_projects
from sqlalchemy import select

from ..access import utcnow
from ..db import DB
from ..models import Order, SecretContainer
from ..schemas import OrderIn, OrderOut
from ..secret_store import create_secret

router = APIRouter()

Caller = lambda action: Annotated[dict, Depends(policy.require(action))]   # noqa: E731

KEY_SIZES = (128, 192, 256)
RSA_SIZES = (2048, 3072, 4096)


def order_out(order: Order) -> OrderOut:
    return OrderOut(
        id=order.id, type=order.order_type, status=order.status, meta=json.loads(order.meta_json), secret_ref=order.secret_id,
        container_ref=order.container_id, project_id=order.project_id, creator_id=order.creator_id,
        created_at=order.created_at, updated_at=order.updated_at,
    )


def _name(meta: dict, default: str) -> str:
    name = meta.get("name") or default
    if not isinstance(name, str) or len(name) > 100:
        raise HTTPException(status_code=400, detail="name is a text of at most 100 characters")
    return name


def _symmetric(db, user: dict, meta: dict):
    algorithm, bits = meta.get("algorithm", "aes"), meta.get("bit_length", 256)
    if algorithm != "aes":
        raise HTTPException(status_code=400, detail="a key order makes aes keys only")
    if bits not in KEY_SIZES:
        raise HTTPException(status_code=400, detail=f"bit_length must be one of {', '.join(map(str, KEY_SIZES))}")
    import base64
    secret = create_secret(db, user=user, name=_name(meta, "order-key"), secret_type="symmetric",
                           payload=base64.b64encode(_secrets.token_bytes(bits // 8)).decode("ascii"), algorithm="aes",
                           bit_length=bits, mode=meta.get("mode", "cbc"), content_type="application/octet-stream", encoding="base64")
    db.flush()
    return secret.id, None


def _rsa(db, user: dict, meta: dict):
    if meta.get("algorithm", "rsa") != "rsa":
        raise HTTPException(status_code=400, detail="an asymmetric order makes rsa key pairs only")
    bits = meta.get("bit_length", 2048)
    if bits not in RSA_SIZES:
        raise HTTPException(status_code=400, detail=f"bit_length must be one of {', '.join(map(str, RSA_SIZES))}")
    phrase = meta.get("pass_phrase")
    if phrase is not None and (not isinstance(phrase, str) or not phrase):
        raise HTTPException(status_code=400, detail="pass_phrase is a text")
    name = _name(meta, "order-key")
    key = rsa.generate_private_key(public_exponent=65537, key_size=bits)
    encryption = serialization.BestAvailableEncryption(phrase.encode("utf-8")) if phrase else serialization.NoEncryption()
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption).decode("ascii")
    public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode("ascii")
    parts = {"public_key": create_secret(db, user=user, name=f"{name}-public", secret_type="public", payload=public,
                                         algorithm="rsa", bit_length=bits, mode=None, content_type="text/plain"),
             "private_key": create_secret(db, user=user, name=f"{name}-private", secret_type="private", payload=private,
                                          algorithm="rsa", bit_length=bits, mode=None, content_type="text/plain")}
    if phrase:
        parts["private_key_passphrase"] = create_secret(db, user=user, name=f"{name}-passphrase", secret_type="passphrase",
                                                        payload=phrase, algorithm=None, bit_length=None, mode=None)
    db.flush()
    container = SecretContainer(
        name=name, container_type="rsa", project_id=user.get("project_id", "default"), creator_id=user.get("user_id"),
        secret_refs_json=json.dumps([{"name": part, "secret_id": secret.id} for part, secret in parts.items()]),
    )
    db.add(container)
    db.flush()
    return None, container.id


MAKERS = {"key": _symmetric, "asymmetric": _rsa}


@router.post("/orders", status_code=202)
def create_order(body: OrderIn, db: DB, user: Caller("key-manager:order:create")):
    if body.type == "certificate":
        raise HTTPException(status_code=400, detail="certificate orders are not supported: there is no certificate authority; create the certificate yourself and store it as a certificate secret")
    if body.type not in MAKERS:
        raise HTTPException(status_code=400, detail=f"type must be one of {', '.join(MAKERS)}")
    secret_id, container_id = MAKERS[body.type](db, user, body.meta)
    order = Order(order_type=body.type, status="ACTIVE", meta_json=json.dumps(body.meta), secret_id=secret_id,
                  container_id=container_id, project_id=user.get("project_id", "default"), creator_id=user.get("user_id"),
                  created_at=utcnow(), updated_at=utcnow())
    db.add(order)
    db.commit()
    return {"id": order.id, "order_ref": order.id}


def _order_or_404(db, user: dict, order_id: str) -> Order:
    from shared.domain import owns
    order = db.get(Order, order_id)
    if order is None or not owns(user, order.project_id):
        raise HTTPException(status_code=404, detail="Order not found")
    return order


@router.get("/orders", response_model=list[OrderOut])
def list_orders(db: DB, user: Caller("key-manager:order:list"), limit: Annotated[int, Query(ge=1, le=1000)] = 100,
                offset: Annotated[int, Query(ge=0)] = 0):
    stmt = select(Order)
    if (ids := visible_projects(user)) is not None:
        stmt = stmt.where(Order.project_id.in_(ids))
    return [order_out(o) for o in db.scalars(stmt.order_by(Order.created_at, Order.id).offset(offset).limit(limit)).all()]


@router.get("/orders/{order_id}", response_model=OrderOut)
def get_order(order_id: str, db: DB, user: Caller("key-manager:order:show")):
    return order_out(_order_or_404(db, user, order_id))


@router.delete("/orders/{order_id}", status_code=204)
def delete_order(order_id: str, db: DB, user: Caller("key-manager:order:delete")):
    db.delete(_order_or_404(db, user, order_id))
    db.commit()
    return Response(status_code=204)
