"""Budgets: a warning when the costs of a month, or their forecast, reach a part of what was planned. Nothing is stopped."""
from collections.abc import Iterable
from datetime import datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from shared import policy
from shared.auth_middleware import AdminOrInternal
from shared.domain import domain_projects, owns, sees_all, visible_projects
from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from . import costs, notify, prices
from .common import domain_default, month_range, sees_domain
from .db import BUDGETS, DB, lock
from .models import Budget, BudgetDelivery, BudgetNotification, BudgetWarning, now
from .notify import NotificationIn

router = APIRouter()

MAX_BUDGETS = 20                    # of one project or domain
KEEP_RESULTS = timedelta(days=30)

Name = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[^\x00]*[^\x00\s][^\x00]*$")]
Amount = Annotated[Decimal, Field(gt=0, le=10 ** 15, decimal_places=4)]
Thresholds = Annotated[list[Annotated[int, Field(strict=True, ge=1, le=1000)]], Field(min_length=1, max_length=10)]
Notifications = Annotated[list[NotificationIn], Field(max_length=5)]
Basis = Literal["actual", "forecast"]


class _Checked(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("thresholds", check_fields=False)
    @classmethod
    def _ascending(cls, v):
        return sorted(set(v))


class BudgetIn(_Checked):
    name: Name
    amount: Amount = Field(description="for a month, in the currency of the cloud, without tax")
    basis: Basis = Field("actual", description="what is compared: the costs until now, or what the whole month will cost")
    thresholds: Thresholds = Field([50, 80, 100], description="percent of the amount")
    notifications: Notifications = []
    project_id: str | None = None
    domain_id: str | None = Field(None, description="all projects of a domain together")

    @model_validator(mode="after")
    def _one_owner(self):
        if self.project_id and self.domain_id:
            raise ValueError("project_id or domain_id, not both")
        return self


class BudgetPatch(_Checked):
    name: Name = None
    amount: Amount = None
    basis: Basis = None
    thresholds: Thresholds = None
    notifications: Notifications = None


class Reached(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    threshold: int
    cost: Decimal
    at: datetime


class BudgetOut(BaseModel):
    id: str
    name: str
    project_id: str | None
    domain_id: str | None
    amount: Decimal
    currency: str
    basis: str
    thresholds: list[int]
    notifications: list[dict]
    created_at: datetime
    cost: Decimal
    forecast: Decimal
    percent: float
    reached: list[Reached]


# ── what they compare ────────────────────────────────────────────────────────

def _projects(b: Budget) -> list[str]:
    return [b.project_id] if b.project_id else domain_projects(b.domain_id)


def _costs(db: Session, budgets: Iterable[Budget], at: datetime, forecast: bool) -> dict[str, Decimal]:
    """{budget id: the costs of this month until now, or their forecast}"""
    start, end = month_range(at.year, at.month)
    of = {b.id: _projects(b) for b in budgets}
    found = costs.by_project(db, start, end if forecast else at, sorted({p for ids in of.values() for p in ids}), going_on=forecast) if of else {}
    return {b: sum((found.get(p, Decimal(0)) for p in ids), Decimal(0)) for b, ids in of.items()}


def _percent(cost: Decimal, amount: Decimal) -> float:
    """Rounded down: 100 is only there when the budget is used up."""
    return float((cost * 100 / amount).quantize(Decimal("0.1"), ROUND_DOWN))


def _warnings(db: Session, ids: list[str], at: datetime) -> dict[str, list[BudgetWarning]]:
    out: dict[str, list[BudgetWarning]] = {i: [] for i in ids}
    for w in db.scalars(select(BudgetWarning).where(BudgetWarning.budget_id.in_(ids), BudgetWarning.month == at.date().replace(day=1)).order_by(BudgetWarning.threshold)):
        out[w.budget_id].append(w)
    return out


@router.post("/billing/budgets/check")
def check(user: AdminOrInternal, db: DB):
    """Warn of each threshold that is reached for the first time this month. Of several at once only the highest is sent.
    billing-worker calls it after each collection."""
    lock(db, BUDGETS)
    at = now()
    budgets = db.scalars(select(Budget)).all()
    cost, reached = _costs(db, budgets, at, False), _warnings(db, [b.id for b in budgets], at)
    forecast = _costs(db, [b for b in budgets if b.basis == "forecast"], at, True)
    currency, sent = prices.cloud(db).currency, 0
    for b in budgets:
        value, before = forecast[b.id] if b.basis == "forecast" else cost[b.id], {w.threshold for w in reached[b.id]}
        new = [t for t in b.thresholds if value * 100 >= t * b.amount and t not in before]
        if not new:
            continue
        db.add_all(BudgetWarning(budget_id=b.id, month=at.date().replace(day=1), threshold=t, cost=value, at=at) for t in new)
        notify.enqueue(db, b, {
            "budget_id": b.id, "name": b.name, "project_id": b.project_id, "domain_id": b.domain_id, "month": f"{at:%Y-%m}", "threshold": new[-1],
            "basis": b.basis, "percent": _percent(value, b.amount), "amount": str(b.amount), "cost": str(cost[b.id]),
            "forecast": str(value) if b.basis == "forecast" else None, "currency": currency})
        sent += 1
    db.commit()
    if sent:
        notify.WAKE.set()
    return {"warnings": sent}


def forget(db: Session, before: datetime) -> None:
    """The warnings of the months before, and the results of deliveries that are older than KEEP_RESULTS. The caller commits."""
    db.execute(delete(BudgetWarning).where(BudgetWarning.month < before.date()).execution_options(synchronize_session=False))
    db.execute(delete(BudgetDelivery).where(BudgetDelivery.created_at < now() - KEEP_RESULTS, BudgetDelivery.status != "pending").execution_options(synchronize_session=False))


# ── API ──────────────────────────────────────────────────────────────────────

def _gate(verb: str):
    return Annotated[dict, Depends(policy.require(f"billing:budget:{verb}"))]


def _out(db: Session, budgets: list[Budget], shown: dict[str, list[dict]] | None = None) -> list[dict]:
    """`shown`: {budget id: its notifications with new secrets}"""
    at = now()
    cost, forecast, reached = _costs(db, budgets, at, False), _costs(db, budgets, at, True), _warnings(db, [b.id for b in budgets], at)
    currency = prices.cloud(db).currency
    return [{**{c.name: getattr(b, c.name) for c in Budget.__table__.columns}, "currency": currency, "cost": cost[b.id], "forecast": forecast[b.id],
             "percent": _percent((forecast if b.basis == "forecast" else cost)[b.id], b.amount), "reached": reached[b.id],
             "notifications": (shown or {}).get(b.id) or [notify.view(n) for n in b.notifications]} for b in budgets]


def _budget_or_404(db: Session, budget_id: str, user: dict) -> Budget:
    b = db.get(Budget, budget_id)
    if not b or not (owns(user, b.project_id) if b.project_id else sees_domain(user, b.domain_id)):
        raise HTTPException(status_code=404, detail="Budget not found")
    return b


@router.post("/billing/budgets", response_model=BudgetOut, status_code=status.HTTP_201_CREATED)
def create_budget(user: _gate("create"), data: BudgetIn, db: DB):
    """The answer is the only one that has the secrets of webhooks."""
    domain = domain_default(user, data.domain_id, data.project_id)
    project = None if domain else data.project_id or user.get("project_id")
    if domain and not sees_domain(user, domain):
        raise HTTPException(status_code=403, detail="a budget of a domain needs the admin or the admin of that domain")
    if not domain and not project:
        raise HTTPException(status_code=422, detail="project_id or domain_id required")
    if project and not owns(user, project):
        raise HTTPException(status_code=403, detail="not a project of yours")
    todo = notify.prepare(project or user.get("project_id"), data.notifications, {})
    lock(db, BUDGETS)
    if db.scalar(select(func.count()).select_from(Budget).where(Budget.project_id == project if project else Budget.domain_id == domain)) >= MAX_BUDGETS:
        raise HTTPException(status_code=413, detail=f"A project or domain can have {MAX_BUDGETS} budgets")
    b = Budget(**data.model_dump(exclude={"notifications", "project_id", "domain_id"}), project_id=project, domain_id=domain)
    db.add(b)
    db.flush()
    shown = notify.replace(db, b, todo)
    db.commit()
    return _out(db, [b], {b.id: shown})[0]


@router.get("/billing/budgets", response_model=list[BudgetOut])
def list_budgets(user: _gate("list"), db: DB, project_id: str | None = None):
    q = select(Budget).order_by(Budget.created_at, Budget.id)
    if not sees_all(user):
        own = [Budget.domain_id == user.get("domain_id", "default")] if user.get("domain_admin") else []
        q = q.where(or_(Budget.project_id.in_(visible_projects(user)), *own))
    if project_id:
        q = q.where(Budget.project_id == project_id)
    return _out(db, db.scalars(q).all())


@router.get("/billing/budgets/{budget_id}", response_model=BudgetOut)
def get_budget(user: _gate("show"), budget_id: str, db: DB):
    return _out(db, [_budget_or_404(db, budget_id, user)])[0]


@router.get("/billing/budgets/{budget_id}/deliveries")
def budget_deliveries(user: _gate("show"), budget_id: str, db: DB, limit: Annotated[int, Query(ge=1, le=1000)] = 100):
    """What was sent, the newest first; 30 days."""
    D = BudgetDelivery
    q = select(D, BudgetNotification.type).join(BudgetNotification, BudgetNotification.id == D.notification_id).where(
        D.budget_id == _budget_or_404(db, budget_id, user).id).order_by(D.id.desc()).limit(limit)
    return [{"id": d.id, "notification_id": d.notification_id, "type": kind, "month": d.body["month"], "threshold": d.body["threshold"], "status": d.status, "attempts": d.attempts,
             "response_code": d.response_code, "error": d.last_error, "next_retry_at": d.next_retry_at, "created_at": d.created_at} for d, kind in db.execute(q)]


@router.patch("/billing/budgets/{budget_id}", response_model=BudgetOut)
def update_budget(user: _gate("update"), budget_id: str, data: BudgetPatch, db: DB):
    """Only what is given changes; `notifications` replaces all of them. With another amount or basis the thresholds warn anew."""
    given = data.model_dump(exclude_unset=True)
    if not given:
        raise HTTPException(status_code=422, detail="Nothing to change")
    b, todo = _budget_or_404(db, budget_id, user), None
    if "notifications" in given:
        todo = notify.prepare(b.project_id or user.get("project_id"), data.notifications, {n.id: n for n in b.notifications})
    db.rollback()   # the checks took a while: from here on with a lock
    lock(db, BUDGETS)
    b = _budget_or_404(db, budget_id, user)
    if any(given.get(k, getattr(b, k)) != getattr(b, k) for k in ("amount", "basis")):
        db.execute(delete(BudgetWarning).where(BudgetWarning.budget_id == b.id).execution_options(synchronize_session=False))
    for k in given.keys() - {"notifications"}:
        setattr(b, k, given[k])
    shown = notify.replace(db, b, todo) if todo is not None else []
    db.commit()
    return _out(db, [b], {b.id: shown})[0]


@router.delete("/billing/budgets/{budget_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_budget(user: _gate("delete"), budget_id: str, db: DB):
    lock(db, BUDGETS)
    b = _budget_or_404(db, budget_id, user)
    notify.remove(db, BudgetNotification.budget_id == b.id)
    db.execute(delete(BudgetWarning).where(BudgetWarning.budget_id == b.id).execution_options(synchronize_session=False))
    db.execute(delete(Budget).where(Budget.id == b.id).execution_options(synchronize_session=False))
    db.commit()
