from shared.config import load_service_config

load_service_config("messaging-api")

"""cloudx messaging API (Zaqar-like): per-project queues with post / claim / delete, at-least-once, stored in PostgreSQL (docs/messaging.md)."""

import logging
import os
from datetime import timedelta
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Path, Query
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from shared import policy
from shared.cors import cors_origins
from shared.domain import visible_projects
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema

from . import quota, store, sweeper
from .db import DB, engine
from .models import Message, Queue, new_id, now
from .schemas import PostIn, QueueIn, message_ids, stored_size
from .store import find_queue, lock_queue, own_project

logging.basicConfig(level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
                    format="%(asctime)s [%(name)s] %(levelname)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

app = FastAPI(title="cloudx messaging-api", version="1.0.0")
app.add_middleware(CORSMiddleware, allow_origins=cors_origins(), allow_methods=["*"], allow_headers=["*"])
app.add_middleware(RequestIDMiddleware)

Caller = lambda action: Annotated[dict, Depends(policy.require(f"messaging:{action}"))]   # noqa: E731
MessageId = Annotated[int, Path(ge=1, le=2 ** 63 - 1)]
ClaimTtl = Annotated[int, Query(ge=30, le=43200)]
ClaimLimit = Annotated[int, Query(ge=1)]


@app.on_event("startup")
def startup():
    require_schema(engine, "messaging")
    sweeper.start()


@app.get("/health")
def health():
    return {"status": "ok"}


# ── queues ───────────────────────────────────────────────────────────────────

def _project(current: dict) -> str:
    project = own_project(current)
    if not project:
        raise HTTPException(403, "Use a token of a project")
    return project


def _views(db: Session, queues: list[Queue]) -> list[dict]:
    dead = {q.dead_letter_id for q in queues} - {None}
    names = {i: n for i, n in db.execute(select(Queue.id, Queue.name).where(Queue.id.in_(dead)))} if dead else {}
    return [{"id": q.id, "name": q.name, "project_id": q.project_id, "description": q.description, "metadata": q.meta, "default_ttl": q.default_ttl,
             "default_delay": q.default_delay, "max_message_bytes": q.max_message_bytes, "dead_letter_queue": names.get(q.dead_letter_id),
             "max_claims": q.max_claims, "messages": q.message_count, "bytes": q.bytes, "created_at": q.created_at.isoformat() + "Z"} for q in queues]


def _locked(db: Session, queue_id: str) -> Queue:
    q = lock_queue(db, queue_id)
    if not q:   # deleted since it was found
        raise HTTPException(404, "Queue not found")
    return q


def _apply(db: Session, q: Queue, data: QueueIn) -> None:
    """The settings that are in the request, checked together with those that stay. With the project locked."""
    given = data.model_dump(exclude_unset=True)
    if None in (v for k, v in given.items() if k not in ("dead_letter_queue", "max_claims")):
        raise HTTPException(422, "Only dead_letter_queue and max_claims may be null")
    if "metadata" in given:
        given["meta"] = given.pop("metadata")
    ref = given.pop("dead_letter_queue", q.dead_letter_id)
    if ref is None:
        given.setdefault("max_claims", None)
    if (ref is None) != (given.get("max_claims", q.max_claims) is None):
        raise HTTPException(422, "dead_letter_queue and max_claims go together")
    if given.get("default_delay", q.default_delay) >= given.get("default_ttl", q.default_ttl):
        raise HTTPException(422, "default_delay must be shorter than default_ttl")
    if ref != q.dead_letter_id:
        q.dead_letter_id = _dead_letter(db, q, ref).id if ref is not None else None
    for name, value in given.items():
        setattr(q, name, value)


def _dead_letter(db: Session, q: Queue, ref: str) -> Queue:
    """No chains, so messages cannot go round and two queues are always locked in the same order."""
    here = select(Queue).where(Queue.project_id == q.project_id)
    dead = db.scalar(here.where(Queue.name == ref)) or db.scalar(here.where(Queue.id == ref))
    if not dead:
        raise HTTPException(404, "Dead-letter queue not found in the project of the queue")
    if dead.id == q.id:
        raise HTTPException(422, "A queue cannot be its own dead-letter queue")
    if dead.dead_letter_id:
        raise HTTPException(409, f"{dead.name} has a dead-letter queue itself")
    if db.scalar(here.where(Queue.dead_letter_id == q.id).limit(1)):
        raise HTTPException(409, f"{q.name} is the dead-letter queue of another queue")
    return dead


@app.put("/queues/{ref}", status_code=201)
def create_queue(ref: str, current: Caller("queue:create"), db: DB, data: QueueIn | None = None):
    if not store.NAME_RE.match(ref):
        raise HTTPException(422, "Queue name: 1-64 letters, digits, '_' or '-'")
    project = _project(current)
    limits = quota.limits_of(project)
    quota.lock(db, project, limits)
    if db.scalar(select(Queue.id).where(Queue.project_id == project, Queue.name == ref)):
        raise HTTPException(409, "Queue already exists")
    quota.check_queues(db, project, limits)
    q = Queue(id=new_id(), project_id=project, name=ref, default_ttl=3600, default_delay=0)
    _apply(db, q, data or QueueIn())
    db.add(q)
    try:
        db.commit()
    except IntegrityError:   # an API of an older version does not take the lock
        db.rollback()
        raise HTTPException(409, "Queue already exists") from None
    return _views(db, [q])[0]


@app.get("/queues")
def list_queues(current: Caller("queue:list"), db: DB):
    ids = visible_projects(current)
    sel = select(Queue).order_by(Queue.created_at)
    if ids is not None:
        sel = sel.where(Queue.project_id.in_(ids or [own_project(current)]))
    return {"items": _views(db, list(db.scalars(sel)))}


@app.get("/usage")
def usage(current: Caller("queue:list"), db: DB):
    return quota.usage(db, _project(current))


@app.get("/queues/{ref}")
def show_queue(ref: str, current: Caller("queue:show"), db: DB):
    return _views(db, [find_queue(db, ref, current)])[0]


@app.get("/queues/{ref}/stats")
def stats(ref: str, current: Caller("queue:show"), db: DB):
    return store.stats(db, find_queue(db, ref, current))


@app.patch("/queues/{ref}")
def update_queue(ref: str, data: QueueIn, current: Caller("queue:update"), db: DB):
    if not data.model_fields_set:
        raise HTTPException(422, "Nothing to change")
    q = find_queue(db, ref, current)
    quota.lock(db, q.project_id, {})
    q = _locked(db, q.id)
    _apply(db, q, data)
    db.commit()
    return _views(db, [q])[0]


@app.delete("/queues/{ref}", status_code=204)
def delete_queue(ref: str, current: Caller("queue:delete"), db: DB):
    q = find_queue(db, ref, current)
    quota.lock(db, q.project_id, {})
    if users := db.scalars(select(Queue.name).where(Queue.dead_letter_id == q.id).order_by(Queue.name).limit(5)).all():
        raise HTTPException(409, f"It is the dead-letter queue of {', '.join(users)}")
    q = _locked(db, q.id)
    store.remove(db, q)
    db.delete(q)
    db.commit()


# ── messages ─────────────────────────────────────────────────────────────────

def _view(m: Message, with_claim: bool = False) -> dict:
    t = now()

    def left(until):
        return max(0, int((until - t).total_seconds())) if until else 0
    state = "claimed" if left(m.claimed_until) else "delayed" if left(m.visible_at) else "free"
    return {"id": str(m.id), "body": m.body, "ttl": left(m.expires_at), "age": int((t - m.created_at).total_seconds()), "deliveries": m.deliveries,
            "state": state, "delay": left(m.visible_at), "claim_id": m.claim_id if with_claim else None, "origin": m.origin}


@app.post("/queues/{ref}/messages", status_code=201)
def post_messages(ref: str, data: PostIn, current: Caller("message:post"), db: DB):
    q, t = find_queue(db, ref, current), now()
    rows = []
    for m in data.messages:
        size = stored_size(m.body)
        if size > q.max_message_bytes:
            raise HTTPException(413, f"Message body is limited to {q.max_message_bytes} bytes")
        ttl = q.default_ttl if m.ttl is None else m.ttl
        delay = q.default_delay if m.delay is None else m.delay
        if delay >= ttl:
            raise HTTPException(422, "delay must be shorter than ttl")
        rows.append((size, Message(body=m.body, created_at=t, expires_at=t + timedelta(seconds=ttl), visible_at=t + timedelta(seconds=delay) if delay else None)))
    limits = quota.limits_of(q.project_id)
    quota.lock(db, q.project_id, limits)
    q = _locked(db, q.id)
    if q.message_count + len(rows) > store.MAX_MESSAGES:
        store.drop_expired(db, q)
        if q.message_count + len(rows) > store.MAX_MESSAGES:
            raise HTTPException(429, f"Queue is full ({store.MAX_MESSAGES} messages)")
    quota.check_bytes(db, q.project_id, limits, sum(size for size, _ in rows))
    db.add_all([store.add(q, m, size) for size, m in rows])
    db.commit()
    return {"ids": [str(m.id) for _, m in rows]}


@app.get("/queues/{ref}/messages")
def peek(ref: str, current: Caller("message:list"), db: DB, limit: int = 10, marker: Annotated[int, Query(ge=0, le=2 ** 63 - 1)] = 0):
    """Look without claiming; `next` is the marker of the next page."""
    q, limit = find_queue(db, ref, current), max(1, min(limit, 50))
    rows = db.scalars(select(Message).where(store.live(q, now()), Message.id > marker).order_by(Message.id).limit(limit + 1)).all()
    return {"items": [_view(m) for m in rows[:limit]], "next": str(rows[limit - 1].id) if len(rows) > limit else None}


@app.get("/queues/{ref}/messages/{message_id}")
def show_message(ref: str, message_id: MessageId, current: Caller("message:show"), db: DB):
    m = db.scalar(select(Message).where(store.live(find_queue(db, ref, current), now()), Message.id == message_id))
    if not m:
        raise HTTPException(404, "Message not found")
    return _view(m)


def _ack(db: Session, q: Queue, ids: list[int], claim_id: str | None) -> tuple[list[int], list[int]]:
    """Delete those that nobody else holds; (deleted, held under another claim)."""
    q = _locked(db, q.id)
    held = db.scalars(select(Message.id).where(Message.queue_id == q.id, Message.id.in_(ids)).with_for_update()).all()
    mine = store.unclaimed(now())
    gone = store.remove(db, q, Message.id.in_(held), mine if claim_id is None else store.or_(mine, Message.claim_id == claim_id))
    db.commit()
    return gone, [i for i in held if i not in gone]


@app.delete("/queues/{ref}/messages/{message_id}", status_code=204)
def delete_message(ref: str, message_id: MessageId, current: Caller("message:delete"), db: DB, claim_id: str | None = None):
    gone, claimed = _ack(db, find_queue(db, ref, current), [message_id], claim_id)
    if claimed:
        raise HTTPException(409, "Message is claimed; pass its claim_id")
    if not gone:
        raise HTTPException(404, "Message not found")


@app.delete("/queues/{ref}/messages")
def delete_messages(ref: str, ids: str, current: Caller("message:delete"), db: DB, claim_id: str | None = None):
    """Several at once: ids=1,2,3"""
    wanted = message_ids(ids)
    gone, claimed = _ack(db, find_queue(db, ref, current), wanted, claim_id)
    return {"deleted": [str(i) for i in wanted if i in gone], "claimed": [str(i) for i in wanted if i in claimed],
            "not_found": [str(i) for i in wanted if i not in gone and i not in claimed]}


@app.post("/queues/{ref}/pop")
def pop(ref: str, current: Caller("message:pop"), db: DB, limit: ClaimLimit = 1):
    """Take and delete in one step: a message is lost when its consumer fails."""
    q = find_queue(db, ref, current)
    store.settle(db, q)
    q = _locked(db, q.id)
    rows = db.scalars(select(Message).where(store.claimable(q, now())).order_by(Message.id).limit(min(limit, 20)).with_for_update(skip_locked=True)).all()
    items = [_view(m) for m in rows]
    if rows:
        store.remove(db, q, Message.id.in_([m.id for m in rows]))
    db.commit()
    return {"items": items}


@app.post("/queues/{ref}/purge")
def purge(ref: str, current: Caller("message:purge"), db: DB):
    """Delete every message, also claimed and delayed ones."""
    q = _locked(db, find_queue(db, ref, current).id)
    deleted = len(store.remove(db, q))
    db.commit()
    return {"deleted": deleted}


# ── claims ───────────────────────────────────────────────────────────────────

@app.post("/queues/{ref}/claims")
def claim(ref: str, current: Caller("claim:create"), db: DB, ttl: ClaimTtl = 300, limit: ClaimLimit = 10):
    q = find_queue(db, ref, current)
    store.settle(db, q)
    t = now()
    rows = db.scalars(select(Message).where(store.claimable(q, t)).order_by(Message.id).limit(min(limit, 20))
                      .with_for_update(skip_locked=True)).all()   # parallel workers never get the same message
    cid = new_id()
    for m in rows:
        m.claim_id, m.claimed_until, m.deliveries = cid, t + timedelta(seconds=ttl), m.deliveries + 1
    db.commit()
    return {"claim_id": cid if rows else None, "items": [_view(m, True) for m in rows]}


def _claimed(db: Session, q: Queue, claim_id: str, lock: bool = False) -> list[Message]:
    sel = select(Message).where(Message.queue_id == q.id, Message.claim_id == claim_id, Message.claimed_until > now()).order_by(Message.id)
    rows = list(db.scalars(sel.with_for_update() if lock else sel))
    if not rows:
        raise HTTPException(404, "Claim not found, or its time is over")
    return rows


def _claim_view(rows: list[Message], claim_id: str) -> dict:
    return {"claim_id": claim_id, "ttl": int((rows[0].claimed_until - now()).total_seconds()), "items": [_view(m, True) for m in rows]}


@app.get("/queues/{ref}/claims/{claim_id}")
def show_claim(ref: str, claim_id: str, current: Caller("claim:show"), db: DB):
    return _claim_view(_claimed(db, find_queue(db, ref, current), claim_id), claim_id)


@app.patch("/queues/{ref}/claims/{claim_id}")
def renew_claim(ref: str, claim_id: str, current: Caller("claim:renew"), db: DB, ttl: ClaimTtl = 300):
    """The claim ends `ttl` seconds from now."""
    rows = _claimed(db, find_queue(db, ref, current), claim_id, lock=True)
    for m in rows:
        m.claimed_until = now() + timedelta(seconds=ttl)
    db.commit()
    return _claim_view(rows, claim_id)


@app.delete("/queues/{ref}/claims/{claim_id}", status_code=204)
def release_claim(ref: str, claim_id: str, current: Caller("claim:release"), db: DB):
    rows = _claimed(db, find_queue(db, ref, current), claim_id, lock=True)
    db.execute(update(Message).where(Message.id.in_([m.id for m in rows])).values(claim_id=None, claimed_until=None))
    db.commit()
