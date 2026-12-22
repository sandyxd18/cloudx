"""Moving every payload from an old master key to the primary one."""
from cryptography.fernet import InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from .crypto import cipher, primary
from .models import Secret


def _readable_by_primary(token: str) -> bool:
    try:
        primary.decrypt(token.encode("utf-8"))
        return True
    except InvalidToken:
        return False


def _classify(token: str) -> str:
    if _readable_by_primary(token):
        return "current"
    try:
        cipher.decrypt(token.encode("utf-8"))
        return "stale"
    except InvalidToken:
        return "unreadable"


def status(db: Session) -> dict[str, int]:
    """How many payloads the primary key opens (`current`), only an old key opens (`stale`), or no key opens (`unreadable`)."""
    counts = {"payloads": 0, "current": 0, "stale": 0, "unreadable": 0}
    for token in db.scalars(select(Secret.encrypted_payload).where(Secret.encrypted_payload.is_not(None))):
        counts["payloads"] += 1
        counts[_classify(token)] += 1
    return counts


def rotate(db: Session, batch: int = 200) -> dict[str, int]:
    """Write every stale payload again under the primary key, `batch` rows to a commit. Safe to repeat and to stop; a payload
    that no key opens is left as it is and counted."""
    counts = {"payloads": 0, "current": 0, "stale": 0, "unreadable": 0, "rotated": 0}
    ids = list(db.scalars(select(Secret.id).where(Secret.encrypted_payload.is_not(None)).order_by(Secret.id)))
    for start in range(0, len(ids), batch):
        for secret in db.scalars(select(Secret).where(Secret.id.in_(ids[start:start + batch]))):
            counts["payloads"] += 1
            kind = _classify(secret.encrypted_payload)
            if kind == "stale":
                secret.encrypted_payload = cipher.rotate(secret.encrypted_payload.encode("utf-8")).decode("utf-8")
                counts["rotated"] += 1
                kind = "current"
            counts[kind] += 1
        db.commit()
    return counts
