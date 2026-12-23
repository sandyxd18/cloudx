"""billing-api: what the resources of the cloud used, what that costs, and invoices.

measure.py turns the collections of billing-worker into segments, costs.py prices them.
"""
from __future__ import annotations

import base64
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.middleware.cors import CORSMiddleware
from jinja2 import Template
from pydantic import BaseModel, Field
from shared import policy
from shared.auth_middleware import AdminOrInternal, CurrentUser, UserOrInternal
from shared.cors import cors_origins
from shared.domain import can_see, visible_projects
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from . import costs, measure
from .db import DB, INVOICES, SEED, SessionLocal, engine, lock
from .models import ALWAYS, Invoice, InvoiceItem, Rate, RatingSheet, Segment, UsageRecord, utc

try:
    from weasyprint import HTML
    WEASYPRINT_AVAILABLE = True
except (ImportError, OSError):
    WEASYPRINT_AVAILABLE = False

log = logging.getLogger("billing-api")


def init_db():
    require_schema(engine, "billing")
    defaults = [
        RatingSheet(resource_type="vcpu", unit="vcpu-hour", rate_per_unit=Decimal("100.0000"), description="vCPU per hour", currency="IDR"),
        RatingSheet(resource_type="ram", unit="gb-hour", rate_per_unit=Decimal("50.0000"), description="RAM GB per hour", currency="IDR"),
        RatingSheet(resource_type="volume", unit="gb-hour", rate_per_unit=Decimal("25.0000"), description="Volume GB per hour", currency="IDR"),
        RatingSheet(resource_type="floating_ip", unit="hour", rate_per_unit=Decimal("500.0000"), description="Floating IP per hour", currency="IDR"),
        RatingSheet(resource_type="load_balancer", unit="hour", rate_per_unit=Decimal("750.0000"), description="Load balancer per hour", currency="IDR"),
        RatingSheet(resource_type="load_balancer_nlb", unit="hour", rate_per_unit=Decimal("750.0000"), description="NLB Load balancer per hour", currency="IDR"),
        RatingSheet(resource_type="load_balancer_alb", unit="hour", rate_per_unit=Decimal("1000.0000"), description="ALB Load balancer per hour", currency="IDR"),
        # measured, but free until an admin activates them: an upgrade raises nobody's costs
        RatingSheet(resource_type="snapshot", unit="gb-hour", rate_per_unit=Decimal("15.0000"), description="Volume snapshot GB per hour", currency="IDR", is_active=False),
        RatingSheet(resource_type="backup", unit="gb-hour", rate_per_unit=Decimal("10.0000"), description="Volume backup GB per hour", currency="IDR", is_active=False),
        RatingSheet(resource_type="image", unit="gb-hour", rate_per_unit=Decimal("10.0000"), description="Image of a project, GB per hour", currency="IDR", is_active=False),
        RatingSheet(resource_type="object_storage", unit="gb-hour", rate_per_unit=Decimal("10.0000"), description="Object storage GB per hour", currency="IDR", is_active=False),
        RatingSheet(resource_type="share", unit="gb-hour", rate_per_unit=Decimal("25.0000"), description="File share GB per hour", currency="IDR", is_active=False),
        RatingSheet(resource_type="container_vcpu", unit="vcpu-hour", rate_per_unit=Decimal("100.0000"), description="Container vCPU per hour", currency="IDR", is_active=False),
        RatingSheet(resource_type="container_ram", unit="gb-hour", rate_per_unit=Decimal("50.0000"), description="Container RAM GB per hour", currency="IDR", is_active=False),
    ]
    for d in defaults:  # BILLING_RATE_<TYPE> (billing.conf: billing_rate_<type>) overrides the seed; runtime edits: PATCH rating-sheets
        d.rate_per_unit = Decimal(os.getenv(f"BILLING_RATE_{d.resource_type.upper()}", str(d.rate_per_unit)))
    with SessionLocal() as db:
        lock(db, SEED)   # every worker process runs this at startup; without the lock they all see an empty table and seed it
        existing = set(db.execute(select(RatingSheet.resource_type)).scalars().all())
        for rs in defaults:
            if rs.resource_type not in existing:
                db.add(rs)
        db.flush()
        for rs in db.scalars(select(RatingSheet).where(RatingSheet.id.not_in(select(Rate.sheet_id)))).all():   # new, or from before rates had a history
            db.add(Rate(sheet_id=rs.id, valid_from=ALWAYS, rate_per_unit=rs.rate_per_unit, is_active=rs.is_active))
        db.commit()
    log.info("Billing default rating sheet seeded")


@asynccontextmanager
async def _lifespan(_: FastAPI):
    init_db()
    log.info("Billing API started")
    yield


app = FastAPI(
    title="CloudX Billing API",
    description="Rating, usage, invoicing and PDF export for CloudX",
    version="2.0.0",
    lifespan=_lifespan,
)

app.include_router(measure.router)
app.add_middleware(RequestIDMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Pydantic models ───────────────────────────────────────────────────────────

class RatingSheetIn(BaseModel):
    resource_type: str
    unit: str
    rate_per_unit: Decimal
    currency: str = "IDR"
    description: str | None = None
    is_active: bool = True


class RatingSheetOut(BaseModel):
    id: int
    resource_type: str
    unit: str
    rate_per_unit: Decimal
    currency: str
    description: str | None
    is_active: bool
    created_at: datetime

    class Config:
        from_attributes = True


class UsageRecordIn(BaseModel):
    project_id: str
    resource_type: str
    resource_id: str | None = None
    quantity: Decimal
    unit: str
    rate_per_unit: Decimal
    period_start: datetime
    period_end: datetime


class RatingSheetPatch(BaseModel):
    resource_type: str | None = None
    unit: str | None = None
    rate_per_unit: Decimal | None = None
    currency: str | None = None
    description: str | None = None
    is_active: bool | None = None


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


class InvoiceOut(BaseModel):
    id: int
    invoice_number: str
    project_id: str
    period_start: datetime
    period_end: datetime
    subtotal: Decimal
    tax_rate: Decimal
    tax_amount: Decimal
    total: Decimal
    status: str
    notes: str | None
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class InvoiceDetailOut(InvoiceOut):
    items: list[dict]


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
    currency: str = "IDR"
    by_resource: list[dict] = []


# ── Helpers ───────────────────────────────────────────────────────────────────

def _ids(user: dict, project_id: str | None, domain_id: str | None) -> list[str] | None:
    """Projects a listing may cover: None = all (system admin), else the caller's visible projects."""
    ids = visible_projects(user, domain_id)
    if ids is not None and project_id in ids:
        return [project_id]
    if ids is None and project_id:
        return [project_id]
    return ids


def _domain_default(user: dict, domain_id: str | None, project_id: str | None) -> str | None:
    """A domain-scoped token (no project) asks about its own domain unless the request names a domain or project."""
    if domain_id is None and project_id is None and user.get("scope_type") == "domain":
        return user.get("domain_id")
    return domain_id


def _may_use_domain(user: dict, domain_id: str) -> bool:
    """A domain's consolidated invoice ("domain:<id>") belongs to the system admin and that domain's own admin."""
    return user.get("role") == "admin" or (bool(user.get("domain_admin")) and domain_id == user.get("domain_id", "default"))


def _scope(user: dict, project_id: str | None) -> str | None:
    """Admin may pick any project (or None = all); others are pinned to their own."""
    if user.get("role") == "admin":
        return project_id
    return user.get("project_id") or "__none__"


def _month_range(year: int, month: int) -> tuple[datetime, datetime]:
    if not 1 <= month <= 12:
        raise HTTPException(status_code=422, detail="month must be 1-12")
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    end = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=timezone.utc)
    return start, end



def _period(year: int | None, month: int | None, start: datetime | None, end: datetime | None) -> tuple[datetime, datetime]:
    """The month, else from `start` (the first day of this month) until `end` (now)."""
    if (year is None) != (month is None):
        raise HTTPException(status_code=422, detail="year and month go together")
    if year is not None:
        return _month_range(year, month)
    return utc(start) if start else _this_month(), utc(end) if end else datetime.now(timezone.utc)


def _this_month() -> datetime:
    return datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def _finished_month(year: int, month: int) -> tuple[datetime, datetime]:
    start, end = _month_range(year, month)
    if end > datetime.now(timezone.utc):
        raise HTTPException(status_code=422, detail=f"{year}-{month:02d} is not over yet; the summary shows the costs until now")
    return start, end


def _next_invoice_number(db: Session) -> str:
    prefix = f"INV-{datetime.now(timezone.utc):%Y%m%d}-"
    last = db.scalar(select(Invoice.invoice_number).where(Invoice.invoice_number.like(f"{prefix}%"))
                     .order_by(func.length(Invoice.invoice_number).desc(), Invoice.invoice_number.desc()).limit(1))
    return f"{prefix}{int(last[len(prefix):]) + 1 if last else 1:04d}"


def _write_invoice(db: Session, pid: str, pids: list[str], start: datetime, end: datetime, notes: str | None = None) -> tuple[Invoice, bool] | None:
    """The invoice of the usage in [start, end), and whether it is new. None: there is one already and it is right. A
    draft is written again under its number when there is more usage than it has: it was made before the period was over,
    or usage came late. Less usage is no reason, old usage is cleaned up. The caller commits."""
    lock(db, INVOICES)   # the number comes after the highest one, and a period has one invoice
    found = [line for line in costs.lines(db, pids, start, end) if line.rate_per_unit is not None]
    subtotal = sum((line.total for line in found), Decimal("0.00"))
    inv = db.scalar(select(Invoice).where(Invoice.project_id == pid, Invoice.period_start == start, Invoice.period_end == end).limit(1))
    new = inv is None
    if new:
        inv = Invoice(invoice_number=_next_invoice_number(db), project_id=pid, period_start=start, period_end=end,
                      tax_rate=Decimal("0.11"), status="draft", notes=notes)
        db.add(inv)
    elif inv.status != "draft" or subtotal <= inv.subtotal:
        return None
    inv.subtotal, inv.tax_amount = subtotal, subtotal * inv.tax_rate
    inv.total = inv.subtotal + inv.tax_amount
    inv.items = [InvoiceItem(
        resource_type=line.resource_type, resource_id=line.resource_id, quantity=line.quantity, unit=line.unit, rate_per_unit=line.rate_per_unit,
        total=line.total, description=f"{line.resource_name or line.resource_type} ({line.first:%Y-%m-%d %H:%M} - {line.last:%Y-%m-%d %H:%M})"[:255],
    ) for line in found]
    return inv, new


def _invoice_finished_months(db: Session, end: datetime) -> dict:
    """Every project that has usage in a month before `end` gets its invoice, or a complete one. The usage says which
    projects there are: auth-api no longer knows the deleted ones."""
    done = {"created": 0, "updated": 0}
    first = costs.first_usage(db)
    if first is None:
        return done
    start, stop = _month_range(first.year, first.month)
    while stop <= end:
        made = dict(db.execute(select(Invoice.project_id, Invoice.subtotal).where(Invoice.period_start == start, Invoice.period_end == stop)).all())
        for pid, cost in sorted(costs.by_project(db, start, stop).items()):
            if pid in made and cost <= made[pid]:
                continue
            written = _write_invoice(db, pid, [pid], start, stop)
            db.commit()   # one by one: a run that is cut off goes on from here
            if written:
                done["created" if written[1] else "updated"] += 1
        start, stop = _month_range(stop.year, stop.month)
    return done


# ── Rating Sheets ─────────────────────────────────────────────────────────────

@app.post("/billing/rating-sheets", response_model=RatingSheetOut, status_code=status.HTTP_201_CREATED)
def create_rating_sheet(
    user: Annotated[dict, Depends(policy.require("billing:rating-sheet:create"))],
    data: RatingSheetIn,
    db: DB,
):
    rs = RatingSheet(**data.model_dump())
    db.add(rs)
    db.flush()
    db.add(Rate(sheet_id=rs.id, valid_from=datetime.now(timezone.utc), rate_per_unit=rs.rate_per_unit, is_active=rs.is_active))
    db.commit()
    db.refresh(rs)
    return rs


@app.get("/billing/rating-sheets", response_model=list[RatingSheetOut])
def list_rating_sheets(
    user: CurrentUser, db: DB, active_only: bool = True, resource_type: str | None = None,
    limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0),
):
    q = select(RatingSheet)
    if active_only:
        q = q.where(RatingSheet.is_active == True)
    if resource_type:
        q = q.where(RatingSheet.resource_type == resource_type)
    return db.execute(q.order_by(RatingSheet.id).limit(limit).offset(offset)).scalars().all()


@app.get("/billing/rating-sheets/{sheet_id}", response_model=RatingSheetOut)
def get_rating_sheet(user: CurrentUser, sheet_id: int, db: DB):
    rs = db.get(RatingSheet, sheet_id)
    if not rs:
        raise HTTPException(status_code=404, detail="Rating sheet not found")
    return rs


@app.patch("/billing/rating-sheets/{sheet_id}", response_model=RatingSheetOut)
def update_rating_sheet(
    user: Annotated[dict, Depends(policy.require("billing:rating-sheet:update"))],
    sheet_id: int,
    data: RatingSheetPatch,
    db: DB,
):
    rs = db.get(RatingSheet, sheet_id)
    if not rs:
        raise HTTPException(status_code=404, detail="Rating sheet not found")
    for field, value in data.model_dump(exclude_unset=True).items():
        setattr(rs, field, value)
    if {"rate_per_unit", "is_active"} & data.model_fields_set:   # from now on; what was used before keeps its price
        db.add(Rate(sheet_id=rs.id, valid_from=datetime.now(timezone.utc), rate_per_unit=rs.rate_per_unit, is_active=rs.is_active))
    db.commit()
    db.refresh(rs)
    return rs


# ── Usage Records ─────────────────────────────────────────────────────────────

@app.post("/billing/usage-records", response_model=UsageRecordOut, status_code=status.HTTP_201_CREATED)
def create_usage_record(
    user: Annotated[dict, Depends(policy.require("billing:usage-record:create"))],
    data: UsageRecordIn,
    db: DB,
):
    total = data.quantity * data.rate_per_unit
    rec = UsageRecord(**data.model_dump(), total_cost=total)
    db.add(rec)
    db.commit()
    db.refresh(rec)
    return rec


@app.post("/billing/usage-records/batch")
def create_usage_records_batch(user: AdminOrInternal, items: list[UsageBatchItem], db: DB):
    sheets = {
        s.resource_type: s
        for s in db.execute(select(RatingSheet).where(RatingSheet.is_active == True).order_by(RatingSheet.id)).scalars()
    }
    created, skipped, seen = 0, [], set()
    for i, it in enumerate(items):
        rs = sheets.get(it.resource_type)
        if not rs and it.resource_type.startswith("load_balancer_"):
            rs = sheets.get("load_balancer")
        key = (it.project_id, it.resource_type, it.resource_id, it.period_start, it.period_end)
        if not rs:
            skipped.append({"index": i, "reason": "no active rating sheet"})
            continue
        if measure.measured(db, it.resource_type, it.resource_id, utc(it.period_end)):
            skipped.append({"index": i, "reason": "measured"})
            continue
        dup = key in seen or db.execute(
            select(UsageRecord.id).where(
                UsageRecord.project_id == it.project_id,
                UsageRecord.resource_type == it.resource_type,
                UsageRecord.resource_id.is_(None) if it.resource_id is None else UsageRecord.resource_id == it.resource_id,
                UsageRecord.period_start == it.period_start,
                UsageRecord.period_end == it.period_end,
            ).limit(1)
        ).first()
        if dup:
            skipped.append({"index": i, "reason": "duplicate"})
            continue
        seen.add(key)
        db.add(UsageRecord(
            project_id=it.project_id, resource_type=it.resource_type, resource_id=it.resource_id,
            quantity=it.quantity, unit=it.unit or rs.unit, rate_per_unit=rs.rate_per_unit,
            total_cost=it.quantity * rs.rate_per_unit, period_start=it.period_start, period_end=it.period_end,
        ))
        created += 1
    db.commit()
    return {"created": created, "skipped": skipped}


@app.post("/billing/cleanup")
def cleanup_usage_records(user: AdminOrInternal, db: DB, days: int = Query(365, ge=1)):
    """Whole months only, and first the invoices of those months are made: usage goes when it is on one."""
    old = datetime.now(timezone.utc) - timedelta(days=days)
    cutoff = old.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    _invoice_finished_months(db, cutoff)
    res = db.execute(delete(UsageRecord).where(UsageRecord.period_start < cutoff))
    old = db.execute(delete(Segment).where(Segment.ended_at < cutoff))
    db.commit()
    return {"deleted": res.rowcount + old.rowcount}


@app.get("/billing/usage", response_model=list[UsageOut])
def list_usage(
    user: CurrentUser, db: DB, project_id: str | None = None, domain_id: str | None = None, resource_type: str | None = None,
    year: int | None = None, month: int | None = None, period_start: datetime | None = None, period_end: datetime | None = None,
    limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0),
):
    """What each resource used in a period (this month by default), and what it costs. A type without a price has no rate."""
    start, end = _period(year, month, period_start, period_end)
    found = costs.lines(db, _ids(user, project_id, _domain_default(user, domain_id, project_id)), start, end)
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
    q = select(UsageRecord)
    domain_id = _domain_default(user, domain_id, project_id)
    ids = _ids(user, project_id, domain_id)
    if ids is not None:
        q = q.where(UsageRecord.project_id.in_(ids))
    if resource_type:
        q = q.where(UsageRecord.resource_type == resource_type)
    if period_start:
        q = q.where(UsageRecord.period_start >= period_start)
    if period_end:
        q = q.where(UsageRecord.period_end <= period_end)
    q = q.order_by(UsageRecord.created_at.desc(), UsageRecord.id.desc()).limit(limit).offset(offset)
    return db.execute(q).scalars().all()


# ── Invoices ──────────────────────────────────────────────────────────────────

@app.post("/billing/invoices", response_model=InvoiceDetailOut, status_code=status.HTTP_201_CREATED)
def create_invoice(
    user: UserOrInternal,
    db: DB,
    project_id: str | None = None,
    year: int | None = None,
    month: int | None = None,
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    notes: str | None = None,
    domain_id: str | None = None,
):
    pids = None
    domain_id = _domain_default(user, domain_id, project_id)
    if domain_id:
        if not _may_use_domain(user, domain_id):
            raise HTTPException(status_code=403, detail="domain invoices need the admin or the admin of that domain")
        pids = visible_projects(user, domain_id)
    pid = f"domain:{domain_id}" if domain_id else _scope(user, project_id) or user.get("project_id") or "admin"
    now = datetime.now(timezone.utc)
    if year and month:
        p_start, p_end = _finished_month(year, month)
    else:
        p_start = period_start or (now - timedelta(days=30))
        p_end = period_end or now

    written = _write_invoice(db, pid, [pid] if pids is None else pids, p_start, p_end, notes)
    if not written:
        raise HTTPException(status_code=409, detail="Invoice for this project and period already exists")
    db.commit()
    db.refresh(written[0])
    return _detail(written[0])


@app.post("/billing/invoices/run")
def make_monthly_invoices(user: AdminOrInternal, db: DB, year: int | None = None, month: int | None = None):
    """The invoices that are missing of all finished months, until the given one or the last one. Safe to repeat."""
    if (year is None) != (month is None):
        raise HTTPException(status_code=422, detail="year and month go together")
    end = _this_month() if year is None else _finished_month(year, month)[1]
    return _invoice_finished_months(db, end)


def _detail(inv: Invoice) -> dict:
    out = {c.name: getattr(inv, c.name) for c in Invoice.__table__.columns}
    return {**out, "items": [{c.name: getattr(i, c.name) for c in InvoiceItem.__table__.columns} for i in inv.items]}


@app.get("/billing/invoices", response_model=list[InvoiceOut])
def list_invoices(
    user: CurrentUser, db: DB, project_id: str | None = None, status: str | None = None, domain_id: str | None = None,
    limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0),
):
    q = select(Invoice)
    domain_id = _domain_default(user, domain_id, project_id)
    ids = _ids(user, project_id, domain_id)
    if ids is not None:
        # a domain's consolidated invoice is stored as project "domain:<id>"
        q = q.where(Invoice.project_id.in_(ids + [f"domain:{domain_id}"] if domain_id and _may_use_domain(user, domain_id) else ids))
    if status:
        q = q.where(Invoice.status == status)
    q = q.order_by(Invoice.created_at.desc(), Invoice.id.desc()).limit(limit).offset(offset)
    return db.execute(q).scalars().all()


def _own_invoice(db: Session, user: dict, invoice_id: int) -> Invoice:
    inv = db.get(Invoice, invoice_id)
    if not inv or not (can_see(user, inv.project_id) or inv.project_id == f"domain:{user.get('domain_id')}" and user.get("domain_admin")):
        raise HTTPException(status_code=404, detail="Invoice not found")
    return inv


@app.get("/billing/invoices/{invoice_id}", response_model=InvoiceDetailOut)
def get_invoice(user: CurrentUser, invoice_id: int, db: DB):
    return _detail(_own_invoice(db, user, invoice_id))


@app.post("/billing/invoices/{invoice_id}/pdf")
def generate_invoice_pdf(user: CurrentUser, invoice_id: int, db: DB):
    inv = _own_invoice(db, user, invoice_id)
    items = [{c.name: getattr(i, c.name) for c in i.__table__.columns} for i in inv.items]

    html = Template("""
    <html><body>
    <h1>Invoice {{ invoice.invoice_number }}</h1>
    <p>Project: {{ invoice.project_id }}</p>
    <p>Period: {{ invoice.period_start }} - {{ invoice.period_end }}</p>
    <table border="1">
      <tr><th>Resource</th><th>Qty</th><th>Unit</th><th>Rate</th><th>Total</th></tr>
      {% for item in items %}
      <tr><td>{{ item.resource_type }}</td><td>{{ item.quantity }}</td><td>{{ item.unit }}</td><td>{{ item.rate_per_unit }}</td><td>{{ item.total }}</td></tr>
      {% endfor %}
    </table>
    <p>Subtotal: {{ invoice.subtotal }}</p>
    <p>Tax: {{ invoice.tax_amount }}</p>
    <p>Total: {{ invoice.total }}</p>
    </body></html>
    """).render(invoice=inv, items=items)

    if WEASYPRINT_AVAILABLE:
        pdf_bytes = HTML(string=html).write_pdf()
        return {"invoice_id": invoice_id, "pdf_base64": base64.b64encode(pdf_bytes).decode()}
    return {"invoice_id": invoice_id, "html": html, "note": "weasyprint not available, returning HTML"}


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
    domain_id = _domain_default(user, domain_id, project_id)
    pids = visible_projects(user, domain_id) if domain_id else None
    pid = f"domain:{domain_id}" if domain_id else _scope(user, project_id) or user.get("project_id") or "admin"
    p_start, p_end = _period(year, month, period_start or datetime.now(timezone.utc) - timedelta(days=30), period_end)
    summary = BillingSummary(project_id=pid, period_start=p_start, period_end=p_end)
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
