"""Who may see and change a secret or a container, and when a secret has expired."""
from datetime import datetime, timezone

from fastapi import HTTPException
from shared.domain import owns
from sqlalchemy.orm import Session

from .models import Secret, SecretContainer


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def aware(moment: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; they were stored as UTC."""
    if moment is not None and moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment


def expired(secret: Secret) -> bool:
    expiration = aware(secret.expiration)
    return expiration is not None and expiration <= utcnow()


def secret_or_404(db: Session, user: dict, secret_id: str, *, allow_expired: bool = False) -> Secret:
    """A secret of another project is as absent as one that never existed; so is an expired one, except to delete it
    (otherwise nobody could ever remove it)."""
    secret = db.get(Secret, secret_id)
    if secret is None or (expired(secret) and not allow_expired) or not owns(user, secret.project_id):
        raise HTTPException(status_code=404, detail="Secret not found")
    return secret


def container_or_404(db: Session, user: dict, container_id: str) -> SecretContainer:
    container = db.get(SecretContainer, container_id)
    if container is None or not owns(user, container.project_id):
        raise HTTPException(status_code=404, detail="Container not found")
    return container
