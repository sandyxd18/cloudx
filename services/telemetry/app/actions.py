"""What an alarm does when it comes into a state: call a webhook, publish to a topic, change a scaling group.

What is to do is a row that is written together with the new state, so it is done although the controller that evaluates goes down. Threads of
the API do it, on every controller (see shared/webhooks.py)."""
import json
import logging
import os
import random
import secrets
import threading
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, Field, model_validator
from shared import webhooks
from shared.webhooks import LEASE, PER_PROJECT, SLOTS, WAITS
from sqlalchemy import and_, delete, exists, func, or_, select, text
from sqlalchemy.orm import Session

from . import targets
from .db import SessionLocal
from .models import AlarmAction, AlarmDelivery, TelemetryAlarm, new_id, now

log = logging.getLogger("telemetry-actions")

ALLOW_PRIVATE = os.getenv("TELEMETRY_ALLOW_PRIVATE_WEBHOOKS", "").lower() == "true"
MAX_ACTIONS = 5                     # of one alarm
KEEP_FOR = timedelta(days=7)        # results
KEEP_SKIPPED = timedelta(days=1)    # a repeated scaling of a group that is at its maximum makes many
BATCH = 1000
LOCK = 724015
WAKE = threading.Event()
REF = r"^[A-Za-z0-9_-]{1,64}$"


class ActionIn(BaseModel):
    id: str | None = None   # of an action that the alarm has: it keeps its secret
    on: Literal["alarm", "ok", "insufficient_data"]
    type: Literal["webhook", "topic", "scaling_group"]
    url: str | None = Field(None, max_length=512)
    topic: str | None = Field(None, pattern=REF, description="Name or id")
    group_id: str | None = Field(None, pattern=REF)
    change: Literal["add", "remove"] | None = Field(None, description="Servers of the group: `amount` of them")
    amount: int | None = Field(None, ge=1, le=1000, description="1 when it is not given")
    unit: Literal["servers", "percent"] | None = Field(None, description="servers when it is not given; percent of those that the group has, at least one")
    repeat: bool | None = Field(None, description="Every period while the state lasts (default for scaling groups)")

    @model_validator(mode="after")
    def complete(self):
        needs = {"webhook": {"url"}, "topic": {"topic"}, "scaling_group": {"group_id", "change"}}[self.type]
        given = {n for n in ("url", "topic", "group_id", "change") if getattr(self, n) is not None}
        if given != needs:
            raise ValueError(f"an action of type {self.type} has {' and '.join(sorted(needs))}")
        if self.type != "scaling_group" and self.repeat:
            raise ValueError("only the action of a scaling group can be repeated")
        if self.type != "scaling_group" and (self.amount is not None or self.unit):
            raise ValueError("amount and unit are for the action of a scaling group")
        if self.change == "remove" and self.unit == "percent" and (self.amount or 1) > 100:
            raise ValueError("no more than 100 percent can be removed")
        return self


def view(a: AlarmAction) -> dict:
    d = {"id": a.id, "on": a.on_state, "type": a.type}
    return d | {"webhook": lambda: {"url": a.url}, "topic": lambda: {"topic": a.topic, "topic_id": a.topic_id},
                "scaling_group": lambda: {"group_id": a.group_id, "change": a.change, "amount": a.amount, "unit": a.unit, "repeat": a.repeat}}[a.type]()


def prepare(project: str, wanted: list[ActionIn], have: dict[str, AlarmAction]) -> list[dict]:
    """The columns of the wanted actions. It asks other services and the DNS, so call it without a lock."""
    out = []
    for w in wanted:
        old = have.get(w.id) if w.id else None
        if w.id and not old:
            raise HTTPException(404, f"The alarm has no action {w.id}")
        c = {"id": old.id if old else new_id(), "on_state": w.on, "type": w.type, "url": w.url, "group_id": w.group_id, "change": w.change, "amount": w.amount or 1, "unit": w.unit or "servers",
             "topic": None, "topic_id": None, "secret": None, "repeat": w.type == "scaling_group" and w.repeat is not False}
        try:
            if w.type == "webhook":
                c["secret"] = old.secret if old and old.secret else secrets.token_urlsafe(32)
                if not old or old.url != w.url:
                    webhooks.check_url(w.url, ALLOW_PRIVATE)
            elif w.type == "topic":
                if not (t := targets.topic(project, w.topic)):
                    raise HTTPException(404, f"The project has no topic {w.topic}")
                c.update(topic=t["name"], topic_id=t["id"])
            elif group := targets.group(project, w.group_id):
                c["group_id"] = group["id"]
            else:
                raise HTTPException(404, f"The project has no scaling group {w.group_id}")
        except ValueError as exc:
            raise HTTPException(422, f"url: {exc}") from None
        except targets.Unavailable:
            raise HTTPException(503, "messaging does not answer" if w.type == "topic" else "orchestration does not answer") from None
        out.append(c)
    return out


def replace(db: Session, alarm: TelemetryAlarm, wanted: list[dict]) -> list[dict]:
    """The actions as answered: with the secrets that are new."""
    have = {a.id: a for a in alarm.actions}
    remove(db, AlarmAction.alarm_id == alarm.id, AlarmAction.id.not_in([w["id"] for w in wanted]))
    out = []
    for i, w in enumerate(wanted):
        a = have.get(w["id"])
        new_secret = {"secret": w["secret"]} if w["secret"] and not (a and a.secret) else {}
        if not a:
            db.add(a := AlarmAction(alarm_id=alarm.id))
        for k, v in {**w, "position": i}.items():
            setattr(a, k, v)
        out.append(view(a) | new_secret)
    db.flush()
    db.expire(alarm, ["actions"])
    return out


def remove(db: Session, *where) -> None:
    ids = select(AlarmAction.id).where(*where)
    db.execute(delete(AlarmDelivery).where(AlarmDelivery.action_id.in_(ids)).execution_options(synchronize_session=False))
    db.execute(delete(AlarmAction).where(*where).execution_options(synchronize_session=False))


# ── what is to do ────────────────────────────────────────────────────────────

def enqueue(db: Session, alarm: TelemetryAlarm, message: dict, t, again: bool = False) -> bool:
    """`again`: the state is not new, so only what is repeated, a period later and when nothing of before waits."""
    done = False
    for a in alarm.actions:
        if a.on_state != alarm.state:
            continue
        if again:
            last = a.last_at and (a.last_at if a.last_at.tzinfo else a.last_at.replace(tzinfo=t.tzinfo))
            if not a.repeat or (last and (t - last).total_seconds() < (alarm.period or 60) - 1):
                continue
            if db.scalar(select(exists().where(AlarmDelivery.action_id == a.id, AlarmDelivery.status == "pending"))):
                continue
        db.add(AlarmDelivery(action_id=a.id, alarm_id=alarm.id, project_id=alarm.project_id, body=message, status="pending", attempts=0))
        a.last_at, done = t, True
    return done


@dataclass(frozen=True)
class Job:
    delivery_id: int
    holder: str
    alarm_id: str
    project_id: str
    type: str
    on_state: str
    url: str | None
    secret: str | None
    topic_id: str | None
    group_id: str | None
    change: str | None
    amount: int
    unit: str
    body: dict


def held(t):
    return and_(AlarmDelivery.holder.is_not(None), AlarmDelivery.next_retry_at > t)


def pick(room: int) -> list[Job]:
    """Take what is due, at most `room` and one of each action; call it again for more."""
    with SessionLocal() as db:
        t = now()
        waits = and_(AlarmDelivery.status == "pending", or_(AlarmDelivery.next_retry_at.is_(None), AlarmDelivery.next_retry_at <= t))
        if room < 1 or not db.scalar(select(exists().where(waits))):
            return []
        if db.get_bind().dialect.name == "postgresql":   # one at a time, or the limits would not hold
            db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK})
        busy = db.execute(select(AlarmDelivery.action_id, AlarmDelivery.project_id).where(AlarmDelivery.status == "pending", held(t))).all()
        actions, projects = {a for a, _ in busy}, Counter(p for _, p in busy)
        found = db.execute(select(AlarmDelivery.action_id, AlarmDelivery.project_id, func.min(AlarmDelivery.id)).where(waits)
                           .group_by(AlarmDelivery.action_id, AlarmDelivery.project_id)).all()
        random.shuffle(found)   # nobody is always the last
        chosen = []
        for action, project, delivery in found:
            if len(chosen) < room and action not in actions and projects[project] < PER_PROJECT:
                projects[project] += 1
                chosen.append(delivery)
        jobs = []
        for d, a in db.execute(select(AlarmDelivery, AlarmAction).join(AlarmAction, AlarmAction.id == AlarmDelivery.action_id)
                               .where(AlarmDelivery.id.in_(chosen)).with_for_update(of=AlarmDelivery, skip_locked=True)):
            d.holder, d.next_retry_at = new_id(), t + timedelta(seconds=LEASE)
            jobs.append(Job(d.id, d.holder, d.alarm_id, d.project_id, a.type, a.on_state, a.url, a.secret, a.topic_id, a.group_id, a.change, a.amount, a.unit, d.body))
        db.commit()
        return jobs


# ── one attempt ──────────────────────────────────────────────────────────────

Result = tuple[str, int | None, str | None]   # success, failed, skipped or retry; HTTP status; why


def _webhook(job: Job) -> Result:
    raw = json.dumps({**job.body, "delivery_id": str(job.delivery_id), "timestamp": now().isoformat()}, sort_keys=True, separators=(",", ":")).encode()
    headers = {"User-Agent": "CloudX-Alarm/2.0", "X-CloudX-Delivery-ID": str(job.delivery_id), "X-CloudX-Event-Type": "telemetry.alarm.state_changed",
               "X-CloudX-Signature": webhooks.signature(job.secret, raw)}
    status, error = webhooks.post(job.url, headers, raw, ALLOW_PRIVATE)
    return "retry" if error else "success", status, error


def _peer(ask, *args) -> Result:
    try:
        r = ask(*args)
    except targets.Unavailable as exc:
        log.warning("an alarm could not reach a service: %s", exc)
        return "retry", None, "The service does not answer"
    if r.ok:
        return "success", r.status_code, None
    try:
        why = str(r.json()["detail"])[:255]
    except (ValueError, KeyError, TypeError):
        why = f"HTTP {r.status_code}"
    return "retry" if r.status_code == 429 or r.status_code >= 500 else "skipped" if r.status_code == 409 else "failed", r.status_code, why


def _scale(job: Job) -> Result:
    with SessionLocal() as db:
        state = db.scalar(select(TelemetryAlarm.state).where(TelemetryAlarm.id == job.alarm_id, TelemetryAlarm.enabled.is_(True)))
    if state != job.on_state:
        return "skipped", None, "The alarm is no longer in this state"
    return _peer(targets.scale, job.project_id, job.group_id, "scale_out" if job.change == "add" else "scale_in", f"Alarm {job.body['name']}: {job.body['reason']}"[:255], job.amount, job.unit)


def finish(job: Job, result: str, status: int | None, error: str | None) -> None:
    with SessionLocal() as db:
        d = db.scalar(select(AlarmDelivery).where(AlarmDelivery.id == job.delivery_id, AlarmDelivery.holder == job.holder).with_for_update())
        if not d:   # deleted meanwhile, or it took so long that another sender has it
            return
        d.attempts, d.response_code, d.last_error, d.holder, d.next_retry_at = d.attempts + 1, status, error, None, None
        waits = WAITS[:2] if job.type == "scaling_group" else WAITS   # what is late there is wrong
        if result != "retry":
            d.status = result
        elif d.attempts <= len(waits):
            d.next_retry_at = now() + timedelta(seconds=waits[d.attempts - 1])
        else:
            d.status = "failed"
        db.commit()


def deliver(job: Job) -> None:
    try:
        do = {"webhook": _webhook, "topic": lambda j: _peer(targets.publish, j.project_id, j.topic_id, j.body), "scaling_group": _scale}[job.type]
        finish(job, *do(job))
    except Exception:   # no result written: it is done again when the time of this sender is over
        log.exception("delivery %s: no result", job.delivery_id)


def run_once() -> int:
    """Do everything that is due, one after the other."""
    done = 0
    while jobs := pick(SLOTS):
        for job in jobs:
            deliver(job)
        done += len(jobs)
    return done


def start():
    """Start the threads; the answer is a function that ends them."""
    return webhooks.start("alarm-actions", pick, deliver, WAKE)


def forget(db: Session) -> None:
    t, D = now(), AlarmDelivery
    old = or_(D.created_at < t - KEEP_FOR, and_(D.status == "skipped", D.created_at < t - KEEP_SKIPPED))
    while ids := db.scalars(select(D.id).where(old, ~held(t) | D.holder.is_(None)).limit(BATCH)).all():
        db.execute(delete(D).where(D.id.in_(ids)).execution_options(synchronize_session=False))
        db.commit()
