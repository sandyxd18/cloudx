"""The warnings of budgets on their way: a signed webhook or a message to a topic.

What is to send is a row that is written together with the warning, so it goes out although the controller goes down.
Threads of the API send it, on every controller (see shared/webhooks.py)."""
import json
import logging
import os
import secrets
import threading
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from shared import catalog, webhooks
from shared.internal import on_behalf_headers
from shared.webhooks import LEASE, SLOTS, WAITS
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from .db import SessionLocal
from .models import Budget, BudgetDelivery, BudgetNotification, new_id, now

log = logging.getLogger("billing-notify")

ALLOW_PRIVATE = os.getenv("BILLING_ALLOW_PRIVATE_WEBHOOKS", "").lower() == "true"
WAKE = threading.Event()
Unavailable = (catalog.CatalogError, catalog.requests.RequestException)


class NotificationIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = Field(None, description="of a notification that the budget has: it keeps its secret")
    type: Literal["webhook", "topic"]
    url: str | None = Field(None, max_length=512)
    topic: str | None = Field(None, pattern=r"^[A-Za-z0-9_-]{1,64}$", description="Name or id")

    @model_validator(mode="after")
    def _complete(self):
        if (self.url is not None, self.topic is not None) != (self.type == "webhook", self.type == "topic"):
            raise ValueError("a webhook has url, and a topic has topic")
        return self


def view(n: BudgetNotification) -> dict:
    return {"id": n.id, "type": n.type, **({"url": n.url} if n.type == "webhook" else {"topic": n.topic, "topic_id": n.topic_id})}


def _member_of(project: str) -> dict:
    """A budget reaches the topics that a member of the project reaches, and nothing else."""
    return on_behalf_headers({"sub": "budget", "username": "budget", "role": "member", "roles": ["member"], "project_id": project, "scope_type": "project"})


def _topic(project: str | None, ref: str) -> dict:
    if not project:
        raise HTTPException(422, "topics belong to a project: use a token for one, or a webhook")
    try:
        r = catalog.request("GET", "messaging", f"/topics/{ref}", headers=_member_of(project), timeout=10)
    except Unavailable:
        raise HTTPException(503, "messaging does not answer") from None
    if r.status_code == 404:
        raise HTTPException(404, f"The project has no topic {ref}")
    if not r.ok:
        raise HTTPException(503, "messaging does not answer")
    return r.json()


def prepare(project: str | None, wanted: list[NotificationIn], have: dict[str, BudgetNotification]) -> list[dict]:
    """The columns of the wanted notifications. It asks messaging and the DNS, so call it without a lock."""
    out = []
    for w in wanted:
        old = have.get(w.id) if w.id else None
        if w.id and not old:
            raise HTTPException(404, f"The budget has no notification {w.id}")
        c = {"id": old.id if old else new_id(), "type": w.type, "url": w.url, "secret": None, "topic": None, "topic_id": None, "topic_project": None}
        if w.type == "webhook":
            c["secret"] = old.secret if old and old.secret else secrets.token_urlsafe(32)
            if not old or old.url != w.url:
                try:
                    webhooks.check_url(w.url, ALLOW_PRIVATE)
                except ValueError as exc:
                    raise HTTPException(422, f"url: {exc}") from None
        elif old and w.topic in (old.topic, old.topic_id):   # maybe of a project that this caller does not use
            c |= {"topic": old.topic, "topic_id": old.topic_id, "topic_project": old.topic_project}
        else:
            t = _topic(project, w.topic)
            c |= {"topic": t["name"], "topic_id": t["id"], "topic_project": project}
        out.append(c)
    return out


def replace(db: Session, budget: Budget, wanted: list[dict]) -> list[dict]:
    """The notifications as answered: with the secrets that are new."""
    have = {n.id: n for n in budget.notifications}
    remove(db, BudgetNotification.budget_id == budget.id, BudgetNotification.id.not_in([w["id"] for w in wanted]))
    out = []
    for i, w in enumerate(wanted):
        n = have.get(w["id"])
        new_secret = {"secret": w["secret"]} if w["secret"] and not (n and n.secret) else {}
        if not n:
            db.add(n := BudgetNotification(budget_id=budget.id))
        for k, v in {**w, "position": i}.items():
            setattr(n, k, v)
        out.append(view(n) | new_secret)
    db.flush()
    db.expire(budget, ["notifications"])
    return out


def remove(db: Session, *where) -> None:
    ids = select(BudgetNotification.id).where(*where)
    db.execute(delete(BudgetDelivery).where(BudgetDelivery.notification_id.in_(ids)).execution_options(synchronize_session=False))
    db.execute(delete(BudgetNotification).where(*where).execution_options(synchronize_session=False))


def enqueue(db: Session, budget: Budget, message: dict) -> None:
    for n in budget.notifications:
        db.add(BudgetDelivery(notification_id=n.id, budget_id=budget.id, body=message, status="pending", attempts=0))


# ── sending ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Job:
    delivery_id: int
    holder: str
    type: str
    url: str | None
    secret: str | None
    topic_id: str | None
    topic_project: str | None
    body: dict


def pick(room: int) -> list[Job]:
    """Take what is due, the oldest first. Without a share for each project, unlike alarms: a budget has a few warnings a month."""
    if room < 1:
        return []
    D, t = BudgetDelivery, now()
    with SessionLocal() as db:
        due = select(D, BudgetNotification).join(BudgetNotification, BudgetNotification.id == D.notification_id).where(
            D.status == "pending", or_(D.next_retry_at.is_(None), D.next_retry_at <= t)).order_by(D.id).limit(room)
        jobs = []
        for d, n in db.execute(due.with_for_update(of=D, skip_locked=True)):
            d.holder, d.next_retry_at = new_id(), t + timedelta(seconds=LEASE)
            jobs.append(Job(d.id, d.holder, n.type, n.url, n.secret, n.topic_id, n.topic_project, d.body))
        db.commit()
        return jobs


Result = tuple[str, int | None, str | None]   # success, failed or retry; HTTP status; why


def _webhook(job: Job) -> Result:
    raw = json.dumps({**job.body, "delivery_id": str(job.delivery_id), "timestamp": now().isoformat()}, sort_keys=True, separators=(",", ":")).encode()
    headers = {"User-Agent": "CloudX-Budget/2.0", "X-CloudX-Delivery-ID": str(job.delivery_id), "X-CloudX-Event-Type": "billing.budget.threshold_reached",
               "X-CloudX-Signature": webhooks.signature(job.secret, raw)}
    status, error = webhooks.post(job.url, headers, raw, ALLOW_PRIVATE)
    return "retry" if error else "success", status, error


def _publish(job: Job) -> Result:
    try:
        r = catalog.request("POST", "messaging", f"/topics/{job.topic_id}/messages", headers=_member_of(job.topic_project), json={"messages": [{"body": job.body}]}, timeout=20)
    except Unavailable as exc:
        log.warning("a budget could not reach messaging: %s", exc)
        return "retry", None, "The service does not answer"
    if r.ok:
        return "success", r.status_code, None
    return "retry" if r.status_code == 429 or r.status_code >= 500 else "failed", r.status_code, f"HTTP {r.status_code}"


def finish(job: Job, result: str, status: int | None, error: str | None) -> None:
    with SessionLocal() as db:
        d = db.scalar(select(BudgetDelivery).where(BudgetDelivery.id == job.delivery_id, BudgetDelivery.holder == job.holder).with_for_update())
        if not d:   # deleted meanwhile, or it took so long that another sender has it
            return
        d.attempts, d.response_code, d.last_error, d.holder, d.next_retry_at = d.attempts + 1, status, error, None, None
        if result != "retry":
            d.status = result
        elif d.attempts <= len(WAITS):
            d.next_retry_at = now() + timedelta(seconds=WAITS[d.attempts - 1])
        else:
            d.status = "failed"
        db.commit()


def deliver(job: Job) -> None:
    try:
        finish(job, *(_webhook if job.type == "webhook" else _publish)(job))
    except Exception:   # no result written: it is done again when the time of this sender is over
        log.exception("delivery %s: no result", job.delivery_id)


def run_once() -> int:
    """Send everything that is due, one after the other."""
    done = 0
    while jobs := pick(SLOTS):
        for job in jobs:
            deliver(job)
        done += len(jobs)
    return done


def start():
    """Start the threads; the answer is a function that ends them."""
    return webhooks.start("budget-warnings", pick, deliver, WAKE)
