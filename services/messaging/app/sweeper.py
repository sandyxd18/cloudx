"""Removes expired messages, ended subscriptions and old deliveries, and moves used up messages to their dead-letter queue. Runs as a thread of the API; with several controllers one of them works at a time."""
import logging
import os
import threading
import time

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from . import store, topics
from .db import SessionLocal, engine
from .models import Message, Queue

log = logging.getLogger("messaging-sweeper")

INTERVAL = float(os.getenv("MESSAGING_SWEEP_INTERVAL", "60"))
LOCK = 724011
RECOUNT_EVERY = 3600
_recount_at = 0.0


def _in_turn(db: Session, ids: list[str], act) -> None:
    """Call act(queue) with the queue locked, each in a transaction of its own; one that fails does not stop the others."""
    db.commit()
    for i in ids:
        try:
            q = store.lock_queue(db, i)
            if q:
                act(q)
            db.commit()
        except Exception:
            db.rollback()
            log.exception("queue %s: failed, next try at the next turn", i)


def recount(db: Session) -> None:
    """Put the counters right: during an upgrade an API of an older version adds and deletes messages without counting."""
    held = func.count(Message.id), func.coalesce(func.sum(Message.size), 0)
    wrong = (select(Queue.id).outerjoin(Message, Message.queue_id == Queue.id).group_by(Queue.id, Queue.message_count, Queue.bytes)
             .having(or_(Queue.message_count != held[0], Queue.bytes != held[1])))

    def fix(q: Queue) -> None:
        q.message_count, q.bytes = db.execute(select(*held).where(Message.queue_id == q.id)).one()
    _in_turn(db, list(db.scalars(wrong)), fix)


def tidy(db: Session) -> None:
    t = store.now()
    ids = set(db.scalars(select(Message.queue_id).where(store.expired(t)).distinct()))
    ids |= set(db.scalars(select(Queue.id).join(Message, Message.queue_id == Queue.id)
                          .where(Queue.dead_letter_id.is_not(None), Message.deliveries >= Queue.max_claims, store.unclaimed(t)).distinct()))

    def act(q: Queue) -> None:
        if q.dead_letter_id:
            store.move_used_up(db, q)
        store.drop_expired(db, q)
    _in_turn(db, sorted(ids), act)


def sweep_once() -> None:
    global _recount_at
    with engine.connect() as lock:
        if engine.dialect.name == "postgresql" and not lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK}):
            return   # another worker or controller is at it
        lock.commit()
        try:
            with SessionLocal() as db:
                if time.monotonic() >= _recount_at:
                    recount(db)
                    _recount_at = time.monotonic() + RECOUNT_EVERY
                tidy(db)
                topics.tidy(db)
        finally:
            if engine.dialect.name == "postgresql":
                lock.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK})
                lock.commit()


def _loop() -> None:
    while True:
        time.sleep(INTERVAL)
        try:
            sweep_once()
        except Exception:   # a database that is away: try again at the next turn
            log.exception("sweep failed")


def start() -> None:
    if INTERVAL > 0:
        threading.Thread(target=_loop, daemon=True, name="messaging-sweeper").start()
