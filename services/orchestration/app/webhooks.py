"""Addresses that change a scaling group by a certain step. Whoever has one needs no account, and can do nothing else with it."""
from __future__ import annotations

import hashlib
import secrets

from sqlalchemy import select

from . import main as own
from . import scaling

MAX = 20         # of one group
CALLS = 10       # of one address in a minute
WINDOW = 60


class TooMany(Exception):
    def __init__(self, wait: int):
        super().__init__(f"At most {CALLS} calls a minute")
        self.wait = wait


def new() -> tuple[str, str]:
    """(the secret part of the address, what is kept of it)"""
    token = secrets.token_urlsafe(32)
    return token, _kept(token)


def _kept(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def call(token: str) -> None:
    """scaling.Unknown: there is no such address. scaling.Refused: the group does not change now."""
    W, now = own.GroupWebhook, scaling._now()
    with own.SessionLocal() as db:
        w = db.scalar(select(W).where(W.token_hash == _kept(token)).with_for_update())
        if not w:
            raise scaling.Unknown("Not found")
        if not 0 <= scaling.since(w.window_at) < WINDOW:
            w.window_at, w.window_calls = now, 0
        if w.window_calls >= CALLS:
            raise TooMany(max(1, WINDOW - int(scaling.since(w.window_at))))
        w.window_calls += 1
        w.last_called_at = now
        hook, group, by, percent = w.id, w.group_id, w.amount if w.change == "add" else -w.amount, w.unit == "percent"
        reason = f"Webhook {w.name or w.id}"
        db.commit()
    result = "error"
    try:
        scaling.change(group, reason, by=by, percent=percent, automatic=True)
        result = "requested"
    except scaling.Refused as exc:
        result = str(exc)
        raise
    finally:
        with own.SessionLocal() as db:
            if w := db.get(W, hook):
                w.last_result = result[:255]
                db.commit()
