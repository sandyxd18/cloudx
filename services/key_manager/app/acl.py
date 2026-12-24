"""Read ACLs and consumers: who may read a secret or a container, and what uses it.

No ACL row means the default: the whole project reads. A row narrows it (project-access false: only the creator, admins
and the listed users) or widens it (listed users of other projects). Changing is never widened: it stays with the project.
"""
import json

from fastapi import HTTPException
from shared import policy
from shared.domain import owns
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .models import Acl, Consumer, SecretContainer

MAX_USERS = 100
MAX_CONSUMERS = 100


def load(db: Session, entity_type: str, entity_id: str) -> Acl | None:
    return db.get(Acl, (entity_type, entity_id, "read"))


def load_all(db: Session, entity_type: str) -> dict[str, Acl]:
    """Every ACL of one kind, by entity id: a list filters with it (ACL rows are few; most things have none)."""
    return {a.entity_id: a for a in db.scalars(select(Acl).where(Acl.entity_type == entity_type, Acl.operation == "read"))}


def users(acl: Acl | None) -> list[str]:
    return json.loads(acl.users_json) if acl else []


def is_manager(user: dict, entity) -> bool:
    """Who sets the ACL: the creator, an admin, a domain admin (the caller has to own the project too)."""
    return user.get("role") == "admin" or bool(user.get("domain_admin")) or (entity.creator_id is not None and user.get("sub") == entity.creator_id)


def may_read(user: dict, entity, acl: Acl | None) -> bool:
    named = user.get("sub") in users(acl) if acl and user.get("sub") else False
    if not owns(user, entity.project_id):
        return named
    return acl is None or acl.project_access or named or is_manager(user, entity)


def forget(db: Session, entity_type: str, entity_id: str) -> None:
    """The entity is gone: so are its ACL and its consumers."""
    db.execute(delete(Acl).where(Acl.entity_type == entity_type, Acl.entity_id == entity_id))
    db.execute(delete(Consumer).where(Consumer.entity_type == entity_type, Consumer.entity_id == entity_id))


def count_consumers(db: Session, entity_type: str, entity_id: str) -> int:
    return db.scalar(select(func.count()).select_from(Consumer).where(Consumer.entity_type == entity_type, Consumer.entity_id == entity_id)) or 0


def guard_delete(db: Session, user: dict, entity_type: str, entity_id: str, force: bool) -> None:
    """409 while something uses the entity; an admin may force it (the policy action key-manager:<type>:force-delete)."""
    n = count_consumers(db, entity_type, entity_id)
    within = db.scalar(select(SecretContainer.id).join(Consumer, (Consumer.entity_type == "container") & (Consumer.entity_id == SecretContainer.id))
                       .where(SecretContainer.secret_refs_json.contains(entity_id)).limit(1)) if entity_type == "secret" else None
    if not n and not within:
        return
    if not force:
        why = f"the {entity_type} has {n} consumer(s)" if n else f"the secret is part of the container {within}, which has consumers"
        raise HTTPException(status_code=409, detail=f"{why}; remove them, or an admin deletes it with force=true")
    policy.check(f"key-manager:{entity_type}:force-delete", user)
