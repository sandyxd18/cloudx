"""Certificates for other services (load-balancer): kept for a user, used on behalf of one, read, and let go."""
import base64
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from shared import policy
from shared.auth_middleware import require_admin_or_internal, require_user_or_internal
from sqlalchemy import select

from .. import acl
from ..access import container_or_404, secret_or_404
from ..crypto import cipher
from ..db import DB
from ..models import Acl, Consumer, Secret, SecretContainer
from ..schemas import ConsumerIn, ConsumerKey
from .consumers import add, find

router = APIRouter(prefix="/internal/containers")
Service = Annotated[dict, Depends(require_admin_or_internal)]
PARTS = {"certificate": "certificate", "private_key": "private", "intermediates": "opaque"}   # name in the container -> secret type


class CertificateIn(BaseModel):
    project_id: str
    creator_id: str | None = None
    name: str = Field(..., max_length=110)
    certificate: str = Field(..., min_length=1)
    private_key: str = Field(..., min_length=1)
    intermediates: str | None = None
    consumer: ConsumerIn


def _secrets(container: SecretContainer) -> dict[str, str]:
    """name -> secret id; a bare id of a generic container is its own name."""
    return {r if isinstance(r, str) else r["name"] or r["secret_id"]: r if isinstance(r, str) else r["secret_id"] for r in json.loads(container.secret_refs_json)}


def _payload(name: str, secret: Secret) -> str:
    if secret.encrypted_payload is None:
        raise HTTPException(status_code=400, detail=f"{name}: the secret has no payload yet")
    text = cipher.decrypt(secret.encrypted_payload.encode("utf-8")).decode("utf-8")
    try:
        return base64.b64decode(text).decode("utf-8") if secret.payload_content_encoding == "base64" else text
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail=f"{name}: the secret is not text (PEM)") from None


def _out(container: SecretContainer, secrets: dict[str, Secret]) -> dict:
    return {"id": container.id, "name": container.name, "container_type": container.container_type, "payloads": {n: _payload(n, s) for n, s in secrets.items()}}


@router.post("", status_code=201)
def keep(payload: CertificateIn, db: DB, _: Service):
    """A new container of the project, in use by `consumer` from the start. Its private key is read by the creator and admins only:
    a service that takes a key in never gave it to the rest of the project."""
    refs = []
    for part, kind in PARTS.items():
        if not (value := getattr(payload, part)):
            continue
        secret = Secret(name=f"{payload.name}-{part}", secret_type=kind, project_id=payload.project_id, creator_id=payload.creator_id,
                        payload_content_type="text/plain", encrypted_payload=cipher.encrypt(value.encode("utf-8")).decode("utf-8"))
        db.add(secret)
        db.flush()
        refs.append({"name": part, "secret_id": secret.id})
        if part == "private_key":
            db.add(Acl(entity_type="secret", entity_id=secret.id, project_access=False))
    container = SecretContainer(name=payload.name, container_type="certificate", project_id=payload.project_id, creator_id=payload.creator_id, secret_refs_json=json.dumps(refs))
    db.add(container)
    db.flush()
    db.add(Consumer(entity_type="container", entity_id=container.id, creator_id=payload.creator_id, **payload.consumer.model_dump()))
    db.commit()
    return {"id": container.id}


@router.post("/{container_id}/use")
def use(container_id: str, body: ConsumerIn, response: Response, db: DB, user: Annotated[dict, Depends(require_user_or_internal)]):
    """What is in it, for a service that registers itself as a consumer. Judged as the user that the service acts for (X-Caller-Claims):
    the policy and the ACLs of the container and of every secret count."""
    for action in ("container:show", "secret:payload", "consumer:create"):
        policy.check(f"key-manager:{action}", user)
    container = container_or_404(db, user, container_id, write=False)
    out = _out(container, {n: secret_or_404(db, user, i, write=False) for n, i in _secrets(container).items()})
    add(db, user, "container", container, body, response)
    response.status_code = 200
    return out


@router.get("/{container_id}")
def read(container_id: str, db: DB, _: Service):
    """For what is in use already: an ACL that is set later, or an expiration that has passed, does not stop it."""
    if not (container := db.get(SecretContainer, container_id)):
        raise HTTPException(status_code=404, detail="Container not found")
    secrets = {n: db.get(Secret, i) for n, i in _secrets(container).items()}
    if missing := [n for n, s in secrets.items() if s is None]:
        raise HTTPException(status_code=404, detail=f"the container has lost its {', '.join(missing)}")
    return _out(container, secrets)


@router.delete("/{container_id}/consumers", status_code=204)
def let_go(container_id: str, key: Annotated[ConsumerKey, Depends()], db: DB, _: Service, dispose: bool = False):
    """The service does not use it any more; gone already is gone. `dispose`: the container was made by `keep`, so it goes with its last
    consumer, and with it those of its secrets that nothing else uses."""
    if not (container := db.get(SecretContainer, container_id)):
        return
    if consumer := find(db, "container", container, key):
        db.delete(consumer)
        db.flush()
    if dispose and not acl.count_consumers(db, "container", container.id):
        acl.forget(db, "container", container.id)
        db.delete(container)
        db.flush()
        for secret_id in _secrets(container).values():
            shared = db.scalar(select(SecretContainer.id).where(SecretContainer.secret_refs_json.contains(secret_id)).limit(1))
            if not shared and not acl.count_consumers(db, "secret", secret_id) and (secret := db.get(Secret, secret_id)):
                acl.forget(db, "secret", secret_id)
                db.delete(secret)
    db.commit()
