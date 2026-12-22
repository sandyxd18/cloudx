"""Finding queues, and the changes of messages that also change the counters of their queue.

Locks are always taken in this order: project and domain (quota.lock), a queue, its dead-letter queue (which has none itself), messages. A claim
locks messages only, and skips those that are locked, so consumers do not wait for each other or for producers."""
import re
from datetime import datetime, timedelta

from fastapi import HTTPException
from shared.domain import visible_projects
from sqlalchemy import and_, case, delete, exists, func, or_, select
from sqlalchemy.orm import Session

from .models import Message, Queue, now

MAX_MESSAGES = 10000   # in one queue
NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")


def own_project(current: dict) -> str:
    return current.get("project_id") or current.get("tenant_id") or ""   # "" for a domain token


def find_queue(db: Session, ref: str, current: dict) -> Queue:
    """By name in the project of the token (for a domain token: in the projects of the domain), else by id among all that the caller sees."""
    if not NAME_RE.match(ref):
        raise HTTPException(422, "Queue name: 1-64 letters, digits, '_' or '-'")
    visible, own = visible_projects(current), own_project(current)
    named = db.scalars(select(Queue).where(Queue.name == ref, Queue.project_id.in_([own] if own else visible or [])).limit(2)).all()
    if len(named) > 1:
        raise HTTPException(409, "Several projects of the domain have a queue of this name; use its id")
    q = named[0] if named else db.get(Queue, ref)
    if not q or not (named or visible is None or q.project_id in visible):
        raise HTTPException(404, "Queue not found")
    return q


def lock_queue(db: Session, queue_id: str) -> Queue | None:
    return db.scalars(select(Queue).where(Queue.id == queue_id).with_for_update().execution_options(populate_existing=True)).first()


# ── which messages ───────────────────────────────────────────────────────────

def unclaimed(t: datetime):
    return or_(Message.claimed_until.is_(None), Message.claimed_until <= t)


def live(q: Queue, t: datetime):
    """A claimed message is there until the claim ends, whatever its ttl."""
    return and_(Message.queue_id == q.id, or_(Message.expires_at > t, Message.claimed_until > t))


def claimable(q: Queue, t: datetime):
    where = [Message.queue_id == q.id, Message.expires_at > t, unclaimed(t), or_(Message.visible_at.is_(None), Message.visible_at <= t)]
    if q.dead_letter_id:
        where.append(Message.deliveries < q.max_claims)
    return and_(*where)


def used_up(q: Queue, t: datetime):
    """Claimed as often as the queue allows, and not acked. Also when it expired meanwhile: it is not lost, it goes to the dead-letter queue."""
    return and_(Message.queue_id == q.id, Message.deliveries >= q.max_claims, unclaimed(t))


def expired(t: datetime):
    return and_(Message.expires_at <= t, unclaimed(t))


def stats(db: Session, q: Queue) -> dict:
    t = now()

    def number(where):
        return func.coalesce(func.sum(case((where, 1), else_=0)), 0)
    total, free, claimed, delayed, size, oldest = db.execute(select(
        func.count(), number(claimable(q, t)), number(Message.claimed_until > t), number(and_(unclaimed(t), Message.visible_at > t)),
        func.coalesce(func.sum(Message.size), 0), func.min(Message.created_at)).where(live(q, t))).one()
    return {"total": total, "free": free, "claimed": claimed, "delayed": delayed, "bytes": int(size),
            "oldest_age": None if oldest is None else int((t - oldest).total_seconds())}


# ── changes, all with the queue locked ───────────────────────────────────────

def add(q: Queue, message: Message, size: int) -> Message:
    message.queue_id, message.size = q.id, size
    q.message_count += 1
    q.bytes += size
    return message


def remove(db: Session, q: Queue, *where) -> list[int]:
    """Delete messages of the queue; their ids."""
    gone = db.execute(delete(Message).where(Message.queue_id == q.id, *where).returning(Message.id, Message.size)
                      .execution_options(synchronize_session=False)).all()
    q.message_count = max(0, q.message_count - len(gone))
    q.bytes = max(0, q.bytes - sum(size for _, size in gone))
    return [i for i, _ in gone]


def drop_expired(db: Session, q: Queue) -> int:
    return len(remove(db, q, expired(now())))


def move_used_up(db: Session, q: Queue) -> int:
    """Messages that were claimed too often go to the dead-letter queue, as far as that has room; the others wait, and are not handed out."""
    dead, t = lock_queue(db, q.dead_letter_id), now()
    if not dead:
        return 0
    if dead.message_count >= MAX_MESSAGES:
        drop_expired(db, dead)
    rows = db.scalars(select(Message).where(used_up(q, t)).order_by(Message.id).limit(max(0, MAX_MESSAGES - dead.message_count))
                      .with_for_update(skip_locked=True)).all()
    for m in rows:
        origin = {"queue": q.name, "queue_id": q.id, "message_id": str(m.id), "deliveries": m.deliveries, "posted_at": m.created_at.isoformat() + "Z"}
        db.add(add(dead, Message(body=m.body, origin=origin, deliveries=0, created_at=t, expires_at=t + timedelta(seconds=dead.default_ttl)), m.size))
    db.flush()
    if rows:
        remove(db, q, Message.id.in_([m.id for m in rows]))
    return len(rows)


def settle(db: Session, q: Queue) -> None:
    """Before messages are handed out: move the used up ones away, in a transaction of its own."""
    if q.dead_letter_id and db.scalar(select(exists().where(used_up(q, now())))):
        locked = lock_queue(db, q.id)
        if locked and locked.dead_letter_id:
            move_used_up(db, locked)
        db.commit()
