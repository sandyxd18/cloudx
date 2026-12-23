"""Topics and their subscriptions. A topic holds no messages: publishing copies each one to every subscription, in one transaction."""
import secrets
from datetime import datetime, timedelta
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query
from shared import outbound
from shared.domain import visible_projects
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import quota, store, webhooks
from .access import Caller, own_project, project_of
from .db import DB
from .models import Delivery, Message, Queue, Subscription, Topic, new_id, now
from .schemas import MAX_BODY, PublishIn, SubscriptionIn, SubscriptionPatch, TopicIn, stored_size

router = APIRouter()

MAX_SUBSCRIPTIONS = 100   # of one topic


def ended(t: datetime):
    return and_(Subscription.expires_at.is_not(None), Subscription.expires_at <= t)


def over(t: datetime):
    """Ended, and nothing waits any more: it can go."""
    return and_(ended(t), Subscription.waiting == 0)


def _remove(db: Session, *where) -> int:
    """Delete subscriptions with their deliveries."""
    ids = list(db.scalars(select(Subscription.id).where(*where).order_by(Subscription.id).with_for_update()))
    db.execute(delete(Delivery).where(Delivery.subscription_id.in_(ids)).execution_options(synchronize_session=False))
    db.execute(delete(Subscription).where(Subscription.id.in_(ids)).execution_options(synchronize_session=False))
    return len(ids)


def release_queue(db: Session, q: Queue) -> None:
    """Before a queue is deleted: 409 when a subscription uses it. With the project locked."""
    uses = or_(Subscription.queue_id == q.id, Subscription.dead_letter_id == q.id)
    _remove(db, uses, over(now()))
    if users := db.scalars(select(Topic.name).join(Subscription, Subscription.topic_id == Topic.id).where(uses).distinct().order_by(Topic.name).limit(5)).all():
        raise HTTPException(409, f"Subscriptions of {', '.join(users)} use it")


def tidy(db: Session) -> None:
    """For the sweeper: subscriptions that are over, and what is too much or too old of finished deliveries."""
    _remove(db, over(now()))
    db.commit()
    webhooks.forget(db)


# ── topics ───────────────────────────────────────────────────────────────────

def _views(db: Session, topics: list[Topic]) -> list[dict]:
    count = dict(db.execute(select(Subscription.topic_id, func.count()).where(Subscription.topic_id.in_([t.id for t in topics])).group_by(Subscription.topic_id)).all())
    return [{"id": t.id, "name": t.name, "project_id": t.project_id, "description": t.description, "metadata": t.meta, "subscriptions": count.get(t.id, 0),
             "created_at": t.created_at.isoformat() + "Z"} for t in topics]


def _find(db: Session, ref: str, current: dict, limits: dict | None = None, lock: bool = False) -> Topic:
    """`lock`: with the project locked, so that nobody else changes the topic, its subscriptions or the queues they use."""
    topic = store.find(db, Topic, ref, current)
    if lock:
        quota.lock(db, topic.project_id, limits or {})
        topic = db.scalar(select(Topic).where(Topic.id == topic.id).execution_options(populate_existing=True))
        if not topic:   # deleted since it was found
            raise HTTPException(404, "Topic not found")
    return topic


def _apply(topic: Topic, data: TopicIn) -> None:
    given = data.model_dump(exclude_unset=True)
    topic.description = given.get("description", topic.description) or ""
    topic.meta = given.get("metadata", topic.meta) or {}


@router.put("/topics/{ref}", status_code=201)
def create_topic(ref: str, current: Caller("topic:create"), db: DB, data: TopicIn | None = None):
    if not store.NAME_RE.match(ref):
        raise HTTPException(422, "Topic name: 1-64 letters, digits, '_' or '-'")
    project = project_of(current)
    limits = quota.limits_of(project)
    quota.lock(db, project, limits)
    if db.scalar(select(Topic.id).where(Topic.project_id == project, Topic.name == ref)):
        raise HTTPException(409, "Topic already exists")
    quota.check_queues(db, project, limits)
    topic = Topic(id=new_id(), project_id=project, name=ref)
    _apply(topic, data or TopicIn())
    db.add(topic)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Topic already exists") from None
    return _views(db, [topic])[0]


@router.get("/topics")
def list_topics(current: Caller("topic:list"), db: DB):
    ids = visible_projects(current)
    sel = select(Topic).order_by(Topic.created_at)
    if ids is not None:
        sel = sel.where(Topic.project_id.in_(ids or [own_project(current)]))
    return {"items": _views(db, list(db.scalars(sel)))}


@router.get("/topics/{ref}")
def show_topic(ref: str, current: Caller("topic:show"), db: DB):
    return _views(db, [_find(db, ref, current)])[0]


@router.patch("/topics/{ref}")
def update_topic(ref: str, data: TopicIn, current: Caller("topic:update"), db: DB):
    topic = _find(db, ref, current, lock=True)
    if not data.model_fields_set:
        raise HTTPException(422, "Nothing to change")
    _apply(topic, data)
    db.commit()
    return _views(db, [topic])[0]


@router.delete("/topics/{ref}", status_code=204)
def delete_topic(ref: str, current: Caller("topic:delete"), db: DB):
    """With its subscriptions, and what still waits for a webhook. Messages in queues stay."""
    topic = _find(db, ref, current, lock=True)
    _remove(db, Subscription.topic_id == topic.id)
    db.delete(topic)
    db.commit()


# ── publishing ───────────────────────────────────────────────────────────────

@router.post("/topics/{ref}/messages", status_code=201)
def publish(ref: str, data: PublishIn, current: Caller("topic:publish"), db: DB):
    """Every queue gets all the messages, or nothing is published. A webhook gets them later; when too many wait there, they fail at once."""
    sizes = [stored_size(m.body) for m in data.messages]
    if max(sizes) > MAX_BODY:
        raise HTTPException(413, f"Message body is limited to {MAX_BODY} bytes")
    limits = quota.limits_of(store.find(db, Topic, ref, current).project_id)
    topic, t = _find(db, ref, current, limits, lock=True), now()
    subs = db.scalars(select(Subscription).where(Subscription.topic_id == topic.id, ~ended(t)).order_by(Subscription.id).with_for_update()
                      .execution_options(populate_existing=True)).all()
    quota.check_bytes(db, topic.project_id, limits, sum(sizes) * len(subs))
    messages = [(new_id(), m.body, size) for m, size in zip(data.messages, sizes)]

    hooks = [s for s in subs if s.url is not None]
    needed = {s.queue_id for s in subs if s.url is None} | {s.dead_letter_id for s in hooks if s.waiting + len(messages) > webhooks.MAX_WAITING}
    queues = {q.id: q for q in db.scalars(select(Queue).where(Queue.id.in_(needed - {None})).order_by(Queue.dead_letter_id.is_(None), Queue.id)
                                          .with_for_update().execution_options(populate_existing=True))}
    for s in subs:
        if q := queues.get(s.queue_id):
            if max(sizes) > q.max_message_bytes:
                raise HTTPException(413, f"Message body is limited to {q.max_message_bytes} bytes by the subscribed queue {q.name}")
            if not store.make_room(db, q, len(messages)):
                raise HTTPException(429, f"The subscribed queue {q.name} is full ({store.MAX_MESSAGES} messages)")
            for mid, body, size in messages:
                db.add(store.add(q, Message(body=body, origin=webhooks.origin_of(topic.name, topic.id, mid, t), created_at=t,
                                            expires_at=t + timedelta(seconds=q.default_ttl),
                                            visible_at=t + timedelta(seconds=q.default_delay) if q.default_delay else None), size))
    for s in hooks:
        for mid, body, size in messages:
            webhooks.enqueue(db, topic, s, queues.get(s.dead_letter_id), mid, body, size, t)
    db.commit()
    if hooks:
        webhooks.WAKE.set()
    return {"ids": [mid for mid, _, _ in messages], "subscriptions": len(subs)}


# ── subscriptions ────────────────────────────────────────────────────────────

def _subscription_views(db: Session, topic: Topic, subs: list[Subscription]) -> list[dict]:
    ids = {i for s in subs for i in (s.queue_id, s.dead_letter_id) if i}
    names = dict(db.execute(select(Queue.id, Queue.name).where(Queue.id.in_(ids))).all()) if ids else {}
    return [{"id": s.id, "topic": topic.name, "type": "queue" if s.url is None else "webhook", "queue": names.get(s.queue_id), "url": s.url,
             "dead_letter_queue": names.get(s.dead_letter_id), "waiting": s.waiting, "expires_at": s.expires_at.isoformat() + "Z" if s.expires_at else None,
             "created_at": s.created_at.isoformat() + "Z"} for s in subs]


def _subscription(db: Session, topic: Topic, subscription_id: str, lock: bool = False) -> Subscription:
    sel = select(Subscription).where(Subscription.id == subscription_id, Subscription.topic_id == topic.id)
    s = db.scalar(sel.with_for_update().execution_options(populate_existing=True) if lock else sel)
    if not s:
        raise HTTPException(404, "Subscription not found")
    return s


def _check_url(url: str) -> None:
    """The sender checks the address again every time; here the caller learns about it at once."""
    try:
        parts = urlsplit(url)
        if not parts.hostname:
            raise ValueError("no host")
        outbound.addresses(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    except (outbound.Refused, ValueError) as exc:
        raise HTTPException(422, f"url: {exc}") from None


def _end(ttl: int | None) -> datetime | None:
    return now() + timedelta(seconds=ttl) if ttl else None


@router.post("/topics/{ref}/subscriptions", status_code=201)
def create_subscription(ref: str, data: SubscriptionIn, current: Caller("subscription:create"), db: DB):
    """The answer is the only one that has the secret of a webhook."""
    if data.url is not None:
        _find(db, ref, current)
        db.commit()
        _check_url(data.url)   # may take a while: without a lock or a connection
    topic = _find(db, ref, current, lock=True)
    _remove(db, Subscription.topic_id == topic.id, over(now()))
    s = Subscription(id=new_id(), topic_id=topic.id, project_id=topic.project_id, url=data.url, expires_at=_end(data.ttl), waiting=0)
    if data.url is None:
        s.queue_id = store.queue_of(db, topic.project_id, data.queue).id
        same = Subscription.queue_id == s.queue_id
    else:
        s.secret = data.secret or secrets.token_urlsafe(32)
        s.dead_letter_id = store.queue_of(db, topic.project_id, data.dead_letter_queue, "Dead-letter queue").id if data.dead_letter_queue is not None else None
        same = Subscription.url == data.url
    here = select(func.count()).select_from(Subscription).where(Subscription.topic_id == topic.id)
    if db.scalar(here.where(same)):
        raise HTTPException(409, "It is subscribed already")
    if db.scalar(here) >= MAX_SUBSCRIPTIONS:
        raise HTTPException(413, f"A topic has at most {MAX_SUBSCRIPTIONS} subscriptions")
    db.add(s)
    db.commit()
    view = _subscription_views(db, topic, [s])[0]
    return view if s.url is None else {**view, "secret": s.secret}


@router.get("/topics/{ref}/subscriptions")
def list_subscriptions(ref: str, current: Caller("subscription:list"), db: DB):
    topic = _find(db, ref, current)
    return {"items": _subscription_views(db, topic, list(db.scalars(select(Subscription).where(Subscription.topic_id == topic.id)
                                                                    .order_by(Subscription.created_at, Subscription.id))))}


@router.get("/topics/{ref}/subscriptions/{subscription_id}")
def show_subscription(ref: str, subscription_id: str, current: Caller("subscription:show"), db: DB):
    topic = _find(db, ref, current)
    return _subscription_views(db, topic, [_subscription(db, topic, subscription_id)])[0]


@router.patch("/topics/{ref}/subscriptions/{subscription_id}")
def update_subscription(ref: str, subscription_id: str, data: SubscriptionPatch, current: Caller("subscription:update"), db: DB):
    topic = _find(db, ref, current, lock=True)
    s = _subscription(db, topic, subscription_id, lock=True)
    given = data.model_dump(exclude_unset=True)
    if not given:
        raise HTTPException(422, "Nothing to change")
    if s.url is None and given.keys() - {"ttl"}:
        raise HTTPException(422, "secret and dead_letter_queue are for a webhook")
    if "ttl" in given:
        s.expires_at = _end(given["ttl"])
    if "secret" in given:
        s.secret = given["secret"]
    if "dead_letter_queue" in given:
        dead = given["dead_letter_queue"]
        s.dead_letter_id = store.queue_of(db, topic.project_id, dead, "Dead-letter queue").id if dead is not None else None
    db.commit()
    return _subscription_views(db, topic, [s])[0]


@router.delete("/topics/{ref}/subscriptions/{subscription_id}", status_code=204)
def delete_subscription(ref: str, subscription_id: str, current: Caller("subscription:delete"), db: DB):
    """What still waits for a webhook is dropped."""
    topic = _find(db, ref, current, lock=True)
    if not _remove(db, Subscription.topic_id == topic.id, Subscription.id == subscription_id):
        raise HTTPException(404, "Subscription not found")
    db.commit()


@router.get("/topics/{ref}/subscriptions/{subscription_id}/deliveries")
def list_deliveries(ref: str, subscription_id: str, current: Caller("delivery:list"), db: DB, state: Literal["pending", "delivered", "failed"] | None = None,
                    limit: int = 20, marker: Annotated[int | None, Query(ge=0, le=2 ** 63 - 1)] = None):
    """The newest first; `next` is the marker of the next page."""
    s, limit, t = _subscription(db, _find(db, ref, current), subscription_id), max(1, min(limit, 100)), now()
    sel = select(Delivery).where(Delivery.subscription_id == s.id).order_by(Delivery.id.desc()).limit(limit + 1)
    if state:
        sel = sel.where(Delivery.state == state)
    if marker is not None:
        sel = sel.where(Delivery.id < marker)
    rows = db.scalars(sel).all()
    return {"items": [{"id": str(d.id), "message_id": d.message_id, "state": d.state, "attempts": d.attempts, "response_code": d.response_code, "error": d.error,
                       "next_try_in": max(0, int((d.next_try_at - t).total_seconds())) if d.next_try_at else None, "published_at": d.published_at.isoformat() + "Z",
                       "finished_at": d.finished_at.isoformat() + "Z" if d.finished_at else None} for d in rows[:limit]],
            "next": str(rows[limit - 1].id) if len(rows) > limit else None}
