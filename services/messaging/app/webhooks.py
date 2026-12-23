"""Sends messages to webhooks. Threads of the API do it, on every controller.

A sender takes a delivery by writing its name and a time into the row. When the time is over and there is no result (the controller went down), any
sender takes it again. So a message arrives at least once: the endpoint finds doubles by the message id."""
import hashlib
import hmac
import json
import logging
import random
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from shared import outbound
from sqlalchemy import delete, exists, func, select, text
from sqlalchemy.orm import Session

from . import store
from .db import SessionLocal
from .models import Delivery, Message, Queue, Subscription, Topic, new_id, now

log = logging.getLogger("messaging-webhooks")

WAITS = (10, 60, 300, 1800)   # seconds between the attempts, so there are five
RETRY_FULL = 1800             # when the dead-letter queue has no room
TIMEOUT, DEADLINE = 10, 20    # of one request
LEASE = 90                    # longer than a request can take, with a slow DNS
PER_SUBSCRIPTION, PER_PROJECT = 2, 8   # requests at the same time, of all controllers together: a slow endpoint holds up neither the project nor others
SLOTS = 16                    # requests at the same time of one process
POLL = 2                      # seconds: what another process published is found this fast
MAX_WAITING = 10000           # of one subscription
KEEP = {"delivered": 100, "failed": 1000}   # of one subscription, and not longer than KEEP_FOR
KEEP_FOR = timedelta(days=7)
LOCK = 724012

WAKE = threading.Event()


@dataclass(frozen=True)
class Job:
    delivery_id: int
    holder: str
    subscription_id: str
    project_id: str
    url: str
    secret: str
    topic: str
    message_id: str
    published_at: datetime
    body: Any


def origin_of(topic: str, topic_id: str, message_id: str, published_at: datetime) -> dict:
    return {"topic": topic, "topic_id": topic_id, "topic_message_id": message_id, "published_at": published_at.isoformat() + "Z"}


# ── changes of deliveries, all with the subscription locked ──────────────────

def enqueue(db: Session, topic: Topic, s: Subscription, dead: Queue | None, message_id: str, body: Any, size: int, t: datetime) -> None:
    """`dead` is the dead-letter queue, locked; only needed when there may be no room."""
    d = Delivery(subscription_id=s.id, project_id=s.project_id, message_id=message_id, body=body, size=size, state="pending", attempts=0, next_try_at=t, published_at=t)
    db.add(d)
    s.waiting += 1
    s.waiting_bytes = (s.waiting_bytes or 0) + size
    if s.waiting > MAX_WAITING:
        d.error = f"{MAX_WAITING} messages wait already"
        if dead:
            _to_dead_letter(db, dead, topic, s, d, t)
        _close(s, d, "failed", t)


def _close(s: Subscription, d: Delivery, state: str, t: datetime) -> None:
    d.state, d.finished_at, d.next_try_at, d.holder, d.body = state, t, None, None, None
    s.waiting -= 1
    s.waiting_bytes -= d.size


def _to_dead_letter(db: Session, dead: Queue, topic: Topic, s: Subscription, d: Delivery, t: datetime) -> bool:
    if not store.make_room(db, dead):
        return False
    origin = {**origin_of(topic.name, topic.id, d.message_id, d.published_at), "subscription_id": s.id, "url": s.url, "attempts": d.attempts, "error": d.error}
    db.add(store.add(dead, Message(body=d.body, origin=origin, created_at=t, expires_at=t + timedelta(seconds=dead.default_ttl)), d.size))
    return True


# ── one attempt ──────────────────────────────────────────────────────────────

def pick(room: int) -> list[Job]:
    """Take deliveries that are due, at most `room` and one of each subscription; call it again for more."""
    with SessionLocal() as db:
        if room < 1 or not db.scalar(select(exists().where(Subscription.waiting > 0))):
            return []
        if db.get_bind().dialect.name == "postgresql":   # one at a time, or the limits would not hold
            db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK})
        t = now()
        subs, projects = Counter(), Counter()
        for sub, project in db.execute(select(Delivery.subscription_id, Delivery.project_id).where(Delivery.holder.is_not(None), Delivery.next_try_at > t)):
            subs[sub] += 1
            projects[project] += 1
        due = (select(Delivery.id).where(Delivery.subscription_id == Subscription.id, Delivery.state == "pending", Delivery.next_try_at <= t)
               .order_by(Delivery.next_try_at, Delivery.id).limit(1).correlate(Subscription).scalar_subquery())
        found = db.execute(select(Subscription.id, Subscription.project_id, due).where(Subscription.waiting > 0)).all()
        random.shuffle(found)   # nobody is always the last
        chosen = []
        for sub, project, delivery in found:
            if delivery is not None and len(chosen) < room and subs[sub] < PER_SUBSCRIPTION and projects[project] < PER_PROJECT:
                projects[project] += 1
                chosen.append(delivery)
        jobs = []
        for d, s, topic in db.execute(select(Delivery, Subscription, Topic.name).join(Subscription, Subscription.id == Delivery.subscription_id)
                                      .join(Topic, Topic.id == Subscription.topic_id).where(Delivery.id.in_(chosen)).with_for_update(of=Delivery, skip_locked=True)):
            d.holder, d.next_try_at = new_id(), t + timedelta(seconds=LEASE)
            jobs.append(Job(d.id, d.holder, s.id, s.project_id, s.url, s.secret, topic, d.message_id, d.published_at, d.body))
        db.commit()
        return jobs


def send(job: Job) -> tuple[int | None, str | None]:
    """(status, error); without an error it arrived."""
    raw = json.dumps({"id": job.message_id, "topic": job.topic, "subscription_id": job.subscription_id, "published_at": job.published_at.isoformat() + "Z",
                      "body": job.body}).encode()
    at = str(int(time.time()))
    signature = hmac.new(job.secret.encode(), at.encode() + b"." + raw, hashlib.sha256).hexdigest()
    headers = {"Content-Type": "application/json", "User-Agent": "CloudX-Messaging/1.0", "X-CloudX-Message-Id": job.message_id, "X-CloudX-Timestamp": at,
               "X-CloudX-Signature": f"sha256={signature}"}
    try:
        with outbound.send("POST", job.url, headers=headers, data=raw, timeout=TIMEOUT, deadline=DEADLINE) as r:
            if 200 <= r.status_code < 300:
                return r.status_code, None
            return r.status_code, f"HTTP {r.status_code}" + (", and redirects are not followed" if r.status_code in outbound.REDIRECTS else "")
    except outbound.Refused as exc:
        return None, str(exc)[:255]
    except TimeoutError:
        return None, "No answer in time"
    except OSError:
        return None, "Connection failed"
    except Exception:
        log.exception("delivery %s could not be made", job.delivery_id)
        return None, "The request could not be made"


def finish(job: Job, status: int | None, error: str | None) -> None:
    with SessionLocal() as db:
        s = db.scalar(select(Subscription).where(Subscription.id == job.subscription_id).with_for_update())
        d = s and db.scalar(select(Delivery).where(Delivery.id == job.delivery_id, Delivery.holder == job.holder).with_for_update())
        if not d:   # deleted meanwhile, or it took so long that another sender has it
            return
        t = now()
        d.attempts, d.response_code, d.error, d.holder = d.attempts + 1, status, error, None
        if error is None:
            _close(s, d, "delivered", t)
        elif d.attempts <= len(WAITS):
            d.next_try_at = t + timedelta(seconds=WAITS[d.attempts - 1])
        else:
            dead = store.lock_queue(db, s.dead_letter_id) if s.dead_letter_id else None
            if not dead or _to_dead_letter(db, dead, db.get(Topic, s.topic_id), s, d, t):
                _close(s, d, "failed", t)
            else:
                d.error, d.next_try_at = f"{error}; the dead-letter queue {dead.name} is full", t + timedelta(seconds=RETRY_FULL)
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


# ── threads ──────────────────────────────────────────────────────────────────

def start():
    """Start sending; the answer is a function that ends it."""
    stop = threading.Event()
    pool = ThreadPoolExecutor(SLOTS, thread_name_prefix="webhook")
    running: set = set()

    def done(future) -> None:
        running.discard(future)
        WAKE.set()

    def loop() -> None:
        while not stop.is_set():
            WAKE.clear()   # before looking: what comes from now on wakes the next round
            try:
                jobs = pick(SLOTS - len(running))
            except Exception:   # a database that is away: try again at the next turn
                log.exception("looking for deliveries failed")
                jobs = []
                stop.wait(POLL)
            for job in jobs:
                future = pool.submit(deliver, job)
                running.add(future)
                future.add_done_callback(done)
            if not jobs:
                WAKE.wait(POLL)

    def end() -> None:
        stop.set()
        WAKE.set()
        thread.join()
        pool.shutdown()
    thread = threading.Thread(target=loop, daemon=True, name="messaging-webhooks")
    thread.start()
    return end


def forget(db: Session) -> None:
    """Delete finished deliveries: old ones, and of each subscription all but the newest."""
    db.execute(delete(Delivery).where(Delivery.finished_at <= now() - KEEP_FOR).execution_options(synchronize_session=False))
    db.commit()
    for state, keep in KEEP.items():
        for sub in db.scalars(select(Delivery.subscription_id).where(Delivery.state == state).group_by(Delivery.subscription_id).having(func.count() > keep)).all():
            last = db.scalar(select(Delivery.id).where(Delivery.subscription_id == sub, Delivery.state == state).order_by(Delivery.id.desc()).offset(keep).limit(1))
            if last is not None:
                db.execute(delete(Delivery).where(Delivery.subscription_id == sub, Delivery.state == state, Delivery.id <= last)
                           .execution_options(synchronize_session=False))
            db.commit()
