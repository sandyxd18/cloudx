"""Sends events to the webhooks that subscribed to them. Threads of the API do it, on every controller (see shared/webhooks.py)."""
import hashlib
import hmac
import json
import logging
import os
import random
import threading
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from shared import webhooks
from shared.webhooks import LEASE, PER_PROJECT, PER_SUBSCRIPTION, SLOTS, WAITS, post
from sqlalchemy import and_, delete, exists, func, or_, select, text
from sqlalchemy.orm import Session

from .db import SessionLocal
from .models import EventLog, WebhookDelivery, WebhookSubscription, new_id, now, value_of

log = logging.getLogger("event-webhooks")

ALLOW_PRIVATE = os.getenv("EVENT_ALLOW_PRIVATE_WEBHOOKS", "").lower() == "true"
KEEP_FOR = timedelta(days=7)   # deliveries, sent or not
BATCH = 1000                   # deliveries that one transaction of the sweep removes
LOCK = 724014
WAKE = threading.Event()


@dataclass(frozen=True)
class Job:
    delivery_id: int
    holder: str
    subscription_id: int
    url: str
    secret: str | None
    event: dict


def matches(subscription: WebhookSubscription, event_type: str) -> bool:
    return any(event_type.startswith(t[:-1]) if t.endswith("*") else event_type == t for t in subscription.types)


def enqueue(db: Session, entry: EventLog) -> None:
    """A delivery for every webhook that wants this event. The subscriptions stay until the end of the transaction."""
    whose = WebhookSubscription.all_projects.is_(True)
    if entry.project_id:
        whose = or_(whose, WebhookSubscription.project_id == entry.project_id)
    for sub in db.scalars(select(WebhookSubscription).where(WebhookSubscription.is_active.is_(True), whose)
                          .order_by(WebhookSubscription.id).with_for_update(read=True, key_share=True)):
        if matches(sub, entry.event_type):
            db.add(WebhookDelivery(subscription_id=sub.id, event_id=entry.id, status="pending"))


def held(t: datetime):
    """With a sender now."""
    return and_(WebhookDelivery.holder.is_not(None), WebhookDelivery.next_retry_at > t)


# ── one attempt ──────────────────────────────────────────────────────────────

def _event(e: EventLog) -> dict:
    at = e.timestamp if e.timestamp.tzinfo else e.timestamp.replace(tzinfo=timezone.utc)
    return {"log_id": e.id, "event_type": e.event_type, "project_id": e.project_id, "resource_type": e.resource_type, "resource_id": e.resource_id,
            "occurred_at": at.isoformat(), "payload": value_of(e.payload)}


def pick(room: int) -> list[Job]:
    """Take deliveries that are due, at most `room` and one of each subscription; call it again for more."""
    with SessionLocal() as db:
        t = now()
        waits = and_(WebhookDelivery.status == "pending", or_(WebhookDelivery.next_retry_at.is_(None), WebhookDelivery.next_retry_at <= t))
        if room < 1 or not db.scalar(select(exists().where(waits))):
            return []
        if db.get_bind().dialect.name == "postgresql":   # one at a time, or the limits would not hold
            db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK})
        subs, projects = Counter(), Counter()
        for sub, project in db.execute(select(WebhookSubscription.id, WebhookSubscription.project_id)
                                       .join(WebhookDelivery, WebhookDelivery.subscription_id == WebhookSubscription.id).where(held(t))):
            subs[sub] += 1
            projects[project] += 1
        due = (select(WebhookDelivery.id).where(WebhookDelivery.subscription_id == WebhookSubscription.id, waits)
               .order_by(func.coalesce(WebhookDelivery.next_retry_at, WebhookDelivery.created_at), WebhookDelivery.id)
               .limit(1).correlate(WebhookSubscription).scalar_subquery())
        found = db.execute(select(WebhookSubscription.id, WebhookSubscription.project_id, due).where(WebhookSubscription.is_active.is_(True))).all()
        random.shuffle(found)   # nobody is always the last
        chosen = []
        for sub, project, delivery in found:
            if delivery is not None and len(chosen) < room and subs[sub] < PER_SUBSCRIPTION and projects[project] < PER_PROJECT:
                projects[project] += 1
                chosen.append(delivery)
        jobs = []
        for d, s, e in db.execute(select(WebhookDelivery, WebhookSubscription, EventLog)
                                  .join(WebhookSubscription, WebhookSubscription.id == WebhookDelivery.subscription_id)
                                  .join(EventLog, EventLog.id == WebhookDelivery.event_id)
                                  .where(WebhookDelivery.id.in_(chosen)).with_for_update(of=WebhookDelivery, skip_locked=True)):
            d.holder, d.next_retry_at = new_id(), t + timedelta(seconds=LEASE)
            jobs.append(Job(d.id, d.holder, s.id, s.endpoint_url, s.secret, _event(e)))
        db.commit()
        return jobs


def body_of(job: Job) -> bytes:
    """Sorted and without spaces: a receiver that writes the JSON it got again in this form signs the same bytes."""
    return json.dumps({**job.event, "event_id": str(job.delivery_id), "timestamp": now().isoformat()}, sort_keys=True, separators=(",", ":")).encode()


def send(job: Job) -> tuple[int | None, str | None]:
    raw = body_of(job)
    headers = {"User-Agent": "CloudX-Event/2.0", "X-CloudX-Event-ID": str(job.delivery_id), "X-CloudX-Event-Type": job.event["event_type"]}
    if job.secret:   # a subscription of 1.0 may have none
        headers["X-CloudX-Signature"] = "sha256=" + hmac.new(job.secret.encode(), raw, hashlib.sha256).hexdigest()
    return post(job.url, headers, raw, ALLOW_PRIVATE)


def finish(job: Job, status: int | None, error: str | None) -> None:
    with SessionLocal() as db:
        d = db.scalar(select(WebhookDelivery).where(WebhookDelivery.id == job.delivery_id, WebhookDelivery.holder == job.holder)
                      .with_for_update(of=WebhookDelivery))
        if not d:   # deleted meanwhile, or it took so long that another sender has it
            return
        d.attempts, d.response_code, d.last_error, d.holder, d.next_retry_at = d.attempts + 1, status, error, None, None
        if error is None:
            d.status = "success"
        elif d.attempts <= len(WAITS):
            d.next_retry_at = now() + timedelta(seconds=WAITS[d.attempts - 1])
        else:
            d.status = "failed"
        db.commit()


def deliver(job: Job) -> None:
    try:
        finish(job, *send(job))
    except Exception:   # no result written: it is sent again when the time of this sender is over
        log.exception("delivery %s: result not stored", job.delivery_id)


def run_once() -> int:
    """Send everything that is due, one after the other."""
    sent = 0
    while jobs := pick(SLOTS):
        for job in jobs:
            deliver(job)
        sent += len(jobs)
    return sent


def start():
    """Start sending; the answer is a function that ends it."""
    return webhooks.start("event-webhooks", pick, deliver, WAKE)


def forget(db: Session) -> None:
    """Delete old deliveries. Those that still wait belong to a subscription that is turned off: the attempts of others end within the hour."""
    old = select(WebhookDelivery.id).where(WebhookDelivery.created_at < now() - KEEP_FOR, ~held(now())).limit(BATCH)
    while ids := db.scalars(old).all():
        db.execute(delete(WebhookDelivery).where(WebhookDelivery.id.in_(ids)).execution_options(synchronize_session=False))
        db.commit()
