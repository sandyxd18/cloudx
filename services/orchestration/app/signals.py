"""Signals for stacks: a server says that its setup is done, and the stack waits for that (OS::Heat::WaitConditionHandle, OS::Heat::WaitCondition).

The address of a handle is its secret. Whoever has it can say "done" or "failed" for this one handle, and nothing else. It is in the
user_data of the server that is to call it, so the stack keeps it as it is.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timezone

from sqlalchemy import delete, select

from shared import catalog

from . import stacks as own

MAX = 100            # signals of one handle, each with an id of its own
MAX_DATA = 4096
_now = lambda: datetime.now(timezone.utc)  # noqa: E731


class Unknown(Exception):
    pass


class Full(Exception):
    pass


def _kept(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new(project_id: str) -> tuple[str, str]:
    """(id, address) of a new handle."""
    base, token = catalog.public_url("orchestration").rstrip("/"), secrets.token_urlsafe(32)
    with own.SessionLocal() as db:
        h = own.Handle(project_id=project_id, token_hash=_kept(token))
        db.add(h)
        db.commit()
        return h.id, f"{base}/stack-signals/{token}"


def there(handle_id: str) -> bool:
    with own.SessionLocal() as db:
        return db.get(own.Handle, handle_id) is not None


def drop(handle_id: str) -> None:
    with own.SessionLocal() as db:
        db.execute(delete(own.Signal).where(own.Signal.handle_id == handle_id))
        db.execute(delete(own.Handle).where(own.Handle.id == handle_id))
        db.commit()


def give(token: str, status: str = "SUCCESS", reason: str | None = None, data=None, name: str | None = None) -> None:
    """One more signal. One with the id of an earlier signal takes its place."""
    with own.SessionLocal() as db:
        h = db.scalar(select(own.Handle).where(own.Handle.token_hash == _kept(token)).with_for_update())
        if not h:
            raise Unknown
        have = {s.name: s for s in db.scalars(select(own.Signal).where(own.Signal.handle_id == h.id))}
        name = name or next(str(i) for i in range(1, len(have) + 2) if str(i) not in have)
        if name not in have and len(have) >= MAX:
            raise Full
        s = have.get(name) or own.Signal(handle_id=h.id, name=name)
        s.status, s.reason, s.created_at = status, (reason or "")[:255] or None, _now()
        s.data = data if data is None or isinstance(data, str) else json.dumps(data)
        db.add(s)
        db.commit()


def received(handle_id: str, project_id: str) -> list | None:
    """What has come for a handle of this project, the oldest first; None when there is no such handle."""
    with own.SessionLocal() as db:
        h = db.get(own.Handle, handle_id)
        if not h or h.project_id != project_id:
            return None
        return list(db.scalars(select(own.Signal).where(own.Signal.handle_id == handle_id).order_by(own.Signal.created_at, own.Signal.name)))
