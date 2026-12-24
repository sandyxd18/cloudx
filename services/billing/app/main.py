"""billing-api: what the resources of the cloud used, what that costs, and invoices.

measure.py turns the collections of billing-worker into segments, prices.py has the rates, costs.py brings both
together, costview.py shows the costs of a month, budgets.py
warns when they reach a limit (notify.py sends that), and invoicing.py makes the invoices.
"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated

from fastapi import Depends, FastAPI, Query, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, model_validator
from shared import policy
from shared.auth_middleware import AdminOrInternal, CurrentUser
from shared.cors import cors_origins
from shared.domain import visible_projects
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema
from sqlalchemy import delete, select

from . import budgets, costs, costview, invoicing, measure, models, notify, prices
from .common import domain_default, period, scope, visible_ids
from .db import DB, SEED, SessionLocal, engine, lock
from .models import ALWAYS, utc

log = logging.getLogger("billing-api")


def init_db():
    require_schema(engine, "billing")
    defaults = [
        models.RatingSheet(resource_type="vcpu", unit="vcpu-hour", rate_per_unit=Decimal("100.0000"), description="vCPU per hour"),
        models.RatingSheet(resource_type="ram", unit="gb-hour", rate_per_unit=Decimal("50.0000"), description="RAM GB per hour"),
        models.RatingSheet(resource_type="volume", unit="gb-hour", rate_per_unit=Decimal("25.0000"), description="Volume GB per hour"),
        models.RatingSheet(resource_type="floating_ip", unit="hour", rate_per_unit=Decimal("500.0000"), description="Floating IP per hour"),
        models.RatingSheet(resource_type="load_balancer", unit="hour", rate_per_unit=Decimal("750.0000"), description="Load balancer per hour"),
        models.RatingSheet(resource_type="load_balancer_nlb", unit="hour", rate_per_unit=Decimal("750.0000"), description="NLB Load balancer per hour"),
        models.RatingSheet(resource_type="load_balancer_alb", unit="hour", rate_per_unit=Decimal("1000.0000"), description="ALB Load balancer per hour"),
        # measured, but free until an admin activates them: an upgrade raises nobody's costs
        models.RatingSheet(resource_type="snapshot", unit="gb-hour", rate_per_unit=Decimal("15.0000"), description="Volume snapshot GB per hour", is_active=False),
        models.RatingSheet(resource_type="backup", unit="gb-hour", rate_per_unit=Decimal("10.0000"), description="Volume backup GB per hour", is_active=False),
        models.RatingSheet(resource_type="image", unit="gb-hour", rate_per_unit=Decimal("10.0000"), description="Image of a project, GB per hour", is_active=False),
        models.RatingSheet(resource_type="object_storage", unit="gb-hour", rate_per_unit=Decimal("10.0000"), description="Object storage GB per hour", is_active=False),
        models.RatingSheet(resource_type="share", unit="gb-hour", rate_per_unit=Decimal("25.0000"), description="File share GB per hour", is_active=False),
        models.RatingSheet(resource_type="container_vcpu", unit="vcpu-hour", rate_per_unit=Decimal("100.0000"), description="Container vCPU per hour", is_active=False),
        models.RatingSheet(resource_type="container_ram", unit="gb-hour", rate_per_unit=Decimal("50.0000"), description="Container RAM GB per hour", is_active=False),
    ]
    for d in defaults:  # BILLING_RATE_<TYPE> (billing.conf: billing_rate_<type>) overrides the seed; runtime edits: PATCH rating-sheets
        d.rate_per_unit = Decimal(os.getenv(f"BILLING_RATE_{d.resource_type.upper()}", str(d.rate_per_unit)))
    with SessionLocal() as db:
        lock(db, SEED)   # every worker process runs this at startup; without the lock they all see an empty table and seed it
        currency = prices.cloud(db).currency
        existing = set(db.scalars(select(models.RatingSheet.resource_type).where(models.RatingSheet.project_id.is_(None), models.RatingSheet.volume_type.is_(None))))
        for rs in defaults:
            if rs.resource_type not in existing:
                rs.currency = currency
                db.add(rs)
        db.flush()
        for rs in db.scalars(select(models.RatingSheet).where(models.RatingSheet.id.not_in(select(models.Rate.sheet_id)))).all():   # new, or from before rates had a history
            db.add(models.Rate(sheet_id=rs.id, valid_from=ALWAYS, rate_per_unit=rs.rate_per_unit, is_active=rs.is_active))
        db.commit()
    log.info("Billing default rating sheet seeded")


@asynccontextmanager
async def _lifespan(_: FastAPI):
    init_db()
    stop = notify.start()
    log.info("Billing API started")
    yield
    stop()   # lets the requests that are on their way finish


app = FastAPI(
    title="CloudX Billing API",
    description="Rating, usage, invoicing and PDF export for CloudX",
    version="2.0.0",
    lifespan=_lifespan,
)

for part in (measure, prices, costview, budgets, invoicing):
    app.include_router(part.router)
app.add_middleware(RequestIDMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Pydantic models ───────────────────────────────────────────────────────────

Amount = Annotated[Decimal, Field(gt=-10 ** 11, lt=10 ** 11)]   # what the columns hold; below zero it is a credit


class UsageRecordIn(BaseModel):
    project_id: str = Field(min_length=1, max_length=64)
    resource_type: str = Field(min_length=1, max_length=32)
    resource_id: str | None = Field(None, max_length=64)
    quantity: Amount
    unit: str = Field(min_length=1, max_length=32)
    rate_per_unit: Amount
    period_start: datetime
    period_end: datetime

    @model_validator(mode="after")
    def _possible(self):
        if abs(self.quantity * self.rate_per_unit) >= 10 ** 11:
            raise ValueError("quantity x rate_per_unit is too large")
        if utc(self.period_end) <= utc(self.period_start):
            raise ValueError("period_end has to be after period_start")
        return self


class UsageBatchItem(BaseModel):
    project_id: str
    resource_type: str
    resource_id: str | None = None
    resource_name: str | None = None
    quantity: Decimal
    unit: str | None = None
    period_start: datetime
    period_end: datetime


class UsageRecordOut(BaseModel):
    id: int
    project_id: str
    resource_type: str
    resource_id: str | None
    quantity: Decimal
    unit: str
    rate_per_unit: Decimal
    total_cost: Decimal
    period_start: datetime
    period_end: datetime
    created_at: datetime

    class Config:
        from_attributes = True


class UsageOut(BaseModel):
    project_id: str
    resource_type: str
    resource_id: str | None
    resource_name: str | None
    quantity: Decimal
    unit: str
    rate_per_unit: Decimal | None
    total_cost: Decimal = Field(validation_alias="total")
    period_start: datetime = Field(validation_alias="first")
    period_end: datetime = Field(validation_alias="last")

    class Config:
        from_attributes = True


class BillingSummary(BaseModel):
    project_id: str
    period_start: datetime
    period_end: datetime
    total_vcpu_hours: Decimal = Decimal("0")
    total_ram_gb_hours: Decimal = Decimal("0")
    total_volume_gb_hours: Decimal = Decimal("0")
    total_floating_ip_hours: Decimal = Decimal("0")
    estimated_cost: Decimal = Decimal("0")
    total_cost: Decimal = Decimal("0")
    currency: str
    by_resource: list[dict] = []


@app.post("/billing/usage-records", response_model=UsageRecordOut, status_code=status.HTTP_201_CREATED)
def create_usage_record(
    user: Annotated[dict, Depends(policy.require("billing:usage-record:create"))],
    data: UsageRecordIn,
    db: DB,
):
    total = data.quantity * data.rate_per_unit
    rec = models.UsageRecord(**data.model_dump(), total_cost=total)
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return rec


@app.post("/billing/usage-records/batch")
def create_usage_records_batch(user: AdminOrInternal, items: list[UsageBatchItem], db: DB):
    rates, now = costs.Rates(db), datetime.now(timezone.utc)
    created, skipped, seen = 0, [], set()
    for i, it in enumerate(items):
        price = next((p for since, p in reversed(rates.of(it.resource_type, it.project_id)) if since <= now), None)
        key = (it.project_id, it.resource_type, it.resource_id, it.period_start, it.period_end)
        if not price or price.rate is None:
            skipped.append({"index": i, "reason": "no active rating sheet"})
            continue
        if measure.measured(db, it.resource_type, it.resource_id, utc(it.period_end)):
            skipped.append({"index": i, "reason": "measured"})
            continue
        dup = key in seen or db.execute(
            select(models.UsageRecord.id).where(
                models.UsageRecord.project_id == it.project_id,
                models.UsageRecord.resource_type == it.resource_type,
                models.UsageRecord.resource_id.is_(None) if it.resource_id is None else models.UsageRecord.resource_id == it.resource_id,
                models.UsageRecord.period_start == it.period_start,
                models.UsageRecord.period_end == it.period_end,
            ).limit(1)
        ).first()
        if dup:
            skipped.append({"index": i, "reason": "duplicate"})
            continue
        seen.add(key)
        db.add(models.UsageRecord(
            project_id=it.project_id, resource_type=it.resource_type, resource_id=it.resource_id,
            quantity=it.quantity, unit=it.unit or price.unit, rate_per_unit=price.rate,
            total_cost=it.quantity * price.rate, period_start=it.period_start, period_end=it.period_end,
        ))
        created += 1
    db.commit()
    return {"created": created, "skipped": skipped}


@app.post("/billing/cleanup")
def cleanup_usage_records(user: AdminOrInternal, db: DB, days: int = Query(365, ge=1)):
    """Whole months only, and first the invoices of those months are made: usage goes when it is on one."""
    old = datetime.now(timezone.utc) - timedelta(days=days)
    cutoff = old.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    invoicing.invoice_finished_months(db, cutoff)
    res = db.execute(delete(models.UsageRecord).where(models.UsageRecord.period_start < cutoff))
    old = db.execute(delete(models.Segment).where(models.Segment.ended_at < cutoff))
    budgets.forget(db, cutoff)
    db.commit()
    return {"deleted": res.rowcount + old.rowcount}


@app.get("/billing/usage", response_model=list[UsageOut])
def list_usage(
    user: CurrentUser, db: DB, project_id: str | None = None, domain_id: str | None = None, resource_type: str | None = None,
    year: int | None = None, month: int | None = None, period_start: datetime | None = None, period_end: datetime | None = None,
    limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0),
):
    """What each resource used in a period (this month by default), and what it costs. A type without a price has no rate."""
    start, end = period(year, month, period_start, period_end)
    found = costs.lines(db, visible_ids(user, project_id, domain_default(user, domain_id, project_id)), start, end)
    return [u for u in found if resource_type in (None, u.resource_type)][offset:offset + limit]


@app.get("/billing/usage-records", response_model=list[UsageRecordOut])
def list_usage_records(
    user: CurrentUser,
    db: DB,
    project_id: str | None = None,
    domain_id: str | None = None,
    resource_type: str | None = None,
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    limit: int = Query(100, ge=1, le=1000),
    offset: int = Query(0, ge=0),
):
    q = select(models.UsageRecord)
    domain_id = domain_default(user, domain_id, project_id)
    ids = visible_ids(user, project_id, domain_id)
    if ids is not None:
        q = q.where(models.UsageRecord.project_id.in_(ids))
    if resource_type:
        q = q.where(models.UsageRecord.resource_type == resource_type)
    if period_start:
        q = q.where(models.UsageRecord.period_start >= period_start)
    if period_end:
        q = q.where(models.UsageRecord.period_end <= period_end)
    q = q.order_by(models.UsageRecord.created_at.desc(), models.UsageRecord.id.desc()).limit(limit).offset(offset)
    return db.execute(q).scalars().all()


@app.get("/billing/summary", response_model=BillingSummary)
@app.get("/billing/summary/{project_id}", response_model=BillingSummary)
def billing_summary(
    user: CurrentUser,
    db: DB,
    project_id: str | None = None,
    year: int | None = None,
    month: int | None = None,
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    domain_id: str | None = None,
):
    domain_id = domain_default(user, domain_id, project_id)
    pids = visible_projects(user, domain_id) if domain_id else None
    pid = f"domain:{domain_id}" if domain_id else scope(user, project_id) or user.get("project_id") or "admin"
    p_start, p_end = period(year, month, period_start or datetime.now(timezone.utc) - timedelta(days=30), period_end)
    summary = BillingSummary(project_id=pid, currency=prices.cloud(db).currency, period_start=p_start, period_end=p_end)
    by_res: dict[str, dict] = {}
    for u in costs.lines(db, [pid] if pids is None else pids, p_start, p_end):
        r = by_res.setdefault(u.resource_type, {"resource_type": u.resource_type, "quantity": Decimal("0"), "cost": Decimal("0")})
        r["quantity"] += u.quantity
        r["cost"] += u.total
    for field, rtype in (("total_vcpu_hours", "vcpu"), ("total_ram_gb_hours", "ram"), ("total_volume_gb_hours", "volume"), ("total_floating_ip_hours", "floating_ip")):
        if rtype in by_res:
            setattr(summary, field, by_res[rtype]["quantity"])
    summary.by_resource = list(by_res.values())
    summary.estimated_cost = summary.total_cost = sum((r["cost"] for r in by_res.values()), Decimal("0"))
    return summary


try:
    from shared.metrics import setup_metrics
    setup_metrics(app, "billing-api")
except Exception:  # best-effort: /metrics is optional, the API must still start
    pass

@app.get("/health")
def health_check():
    return {"status": "ok", "service": "billing-api"}
