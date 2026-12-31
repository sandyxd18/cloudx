"""Invoices: made from the usage of whole months, then issued and paid, or void."""
import base64
import csv
import io
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from jinja2 import Environment
from pydantic import BaseModel, ConfigDict
from shared import policy
from shared.auth_middleware import AdminOrInternal, CurrentUser
from shared.domain import can_see, visible_projects
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from . import costs, prices
from .common import domain_default, finished_month, may_use_domain, month_range, scope, this_month, visible_ids
from .db import DB, INVOICES, lock
from .models import Invoice, InvoiceItem, now, utc

try:
    from weasyprint import HTML
    from weasyprint.urls import URLFetcher
    WEASYPRINT_AVAILABLE = True
except (ImportError, OSError):
    WEASYPRINT_AVAILABLE = False

router = APIRouter()
CENTS = Decimal("0.01")
STEPS = {"issued": ("draft",), "paid": ("issued",), "void": ("draft", "issued", "paid")}   # from which states


class InvoiceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    invoice_number: str
    project_id: str
    period_start: datetime
    period_end: datetime
    currency: str
    subtotal: Decimal
    tax_rate: Decimal
    tax_amount: Decimal
    total: Decimal
    status: str
    notes: str | None
    created_at: datetime
    updated_at: datetime
    issued_at: datetime | None
    paid_at: datetime | None
    voided_at: datetime | None


class InvoiceDetailOut(InvoiceOut):
    items: list[dict]


def _cents(amount: Decimal) -> Decimal:
    return amount.quantize(CENTS, ROUND_HALF_UP)


# ── making them ──────────────────────────────────────────────────────────────

def _next_invoice_number(db: Session) -> str:
    prefix = f"INV-{now():%Y%m%d}-"
    last = db.scalar(select(Invoice.invoice_number).where(Invoice.invoice_number.like(f"{prefix}%"))
                     .order_by(func.length(Invoice.invoice_number).desc(), Invoice.invoice_number.desc()).limit(1))
    return f"{prefix}{int(last[len(prefix):]) + 1 if last else 1:04d}"


def _write_invoice(db: Session, pid: str, pids: list[str], start: datetime, end: datetime, notes: str | None = None) -> tuple[Invoice, bool] | None:
    """The invoice of the usage in [start, end), and whether it is new. None: there is one already and it is right. A
    draft is written again under its number when there is more usage than it has: it was made before the period was over,
    or usage came late. Less usage is no reason, old usage is cleaned up. The caller commits."""
    lock(db, INVOICES)   # the number comes after the highest one, and a period has one invoice
    found = [line for line in costs.lines(db, pids, start, end) if line.rate_per_unit is not None]
    subtotal = _cents(sum((line.total for line in found), Decimal(0)))
    inv = db.scalar(select(Invoice).where(Invoice.project_id == pid, Invoice.period_start == start, Invoice.period_end == end, Invoice.status != "void").limit(1))
    new = inv is None
    if new:
        own = prices.cloud(db)
        inv = Invoice(invoice_number=_next_invoice_number(db), project_id=pid, period_start=start, period_end=end,
                      currency=own.currency, tax_rate=own.tax_rate, status="draft", notes=notes)
        db.add(inv)
    elif inv.status != "draft" or subtotal <= inv.subtotal:
        return None
    inv.subtotal, inv.tax_amount = subtotal, _cents(subtotal * inv.tax_rate)
    inv.total = inv.subtotal + inv.tax_amount
    inv.items = [InvoiceItem(
        resource_type=line.resource_type, resource_id=line.resource_id, quantity=line.quantity, unit=line.unit, rate_per_unit=line.rate_per_unit,
        total=line.total, description=f"{line.resource_name or line.resource_type} ({line.first:%Y-%m-%d %H:%M} - {line.last:%Y-%m-%d %H:%M})"[:255],
    ) for line in found]
    return inv, new


def invoice_finished_months(db: Session, end: datetime) -> dict:
    """Every project that has usage in a month before `end` gets its invoice, or a complete one. The usage says which
    projects there are: auth-api no longer knows the deleted ones."""
    done = {"created": 0, "updated": 0}
    first = costs.first_usage(db)
    if first is None:
        return done
    start, stop = month_range(first.year, first.month)
    while stop <= end:
        drafts, settled = {}, set()   # settled: issued, void (an admin wants none, or makes a new one), or on a longer invoice
        for pid, since, until, state, cost in db.execute(select(Invoice.project_id, Invoice.period_start, Invoice.period_end, Invoice.status, Invoice.subtotal)
                                                         .where(Invoice.period_start <= start, Invoice.period_end >= stop)):
            if state == "draft" and (utc(since), utc(until)) == (start, stop):
                drafts[pid] = cost
            elif state != "void" or (utc(since), utc(until)) == (start, stop):
                settled.add(pid)
        for pid, cost in sorted(costs.by_project(db, start, stop).items()):
            if _cents(cost) <= drafts[pid] if pid in drafts else pid in settled:
                continue
            written = _write_invoice(db, pid, [pid], start, stop)
            db.commit()   # one by one: a run that is cut off goes on from here
            if written:
                done["created" if written[1] else "updated"] += 1
        start, stop = month_range(stop.year, stop.month)
    return done


def _whole_months(start: datetime | None, end: datetime | None) -> tuple[datetime, datetime]:
    if not start and not end:
        last = this_month() - timedelta(days=1)
        return month_range(last.year, last.month)
    start, end = (utc(t).astimezone(timezone.utc) if t else None for t in (start, end))
    if not start or not end or start >= end or any(t != month_range(t.year, t.month)[0] for t in (start, end)):
        raise HTTPException(status_code=422, detail="an invoice is for whole months: period_start and period_end are the first day of a month, 00:00 UTC")
    if end > now():
        raise HTTPException(status_code=422, detail=f"the period until {end:%Y-%m-%d} is not over yet; the summary shows the costs until now")
    return start, end


@router.post("/billing/invoices", response_model=InvoiceDetailOut, status_code=status.HTTP_201_CREATED)
def create_invoice(
    user: Annotated[dict, Depends(policy.require("billing:invoice:create"))],
    db: DB,
    project_id: str | None = None,
    year: int | None = None,
    month: int | None = None,
    period_start: datetime | None = None,
    period_end: datetime | None = None,
    notes: str | None = None,
    domain_id: str | None = None,
):
    """Of a month (the last one by default) or several. The monthly ones make themselves; this is for a domain, or after one was void."""
    if (year is None) != (month is None):
        raise HTTPException(status_code=422, detail="year and month go together")
    start, end = finished_month(year, month) if year is not None else _whole_months(period_start, period_end)
    domain_id = domain_default(user, domain_id, project_id)
    if domain_id and not may_use_domain(user, domain_id):
        raise HTTPException(status_code=403, detail="domain invoices need the admin or the admin of that domain")
    pid = f"domain:{domain_id}" if domain_id else scope(user, project_id) or user.get("project_id") or "admin"
    lock(db, INVOICES)
    other = db.scalar(select(Invoice).where(Invoice.project_id == pid, Invoice.status != "void", Invoice.period_start < end, Invoice.period_end > start,
                                            (Invoice.period_start != start) | (Invoice.period_end != end)).limit(1))
    if other:
        raise HTTPException(status_code=409, detail=f"{other.invoice_number} has a part of this period already; void it first")
    written = _write_invoice(db, pid, visible_projects(user, domain_id) if domain_id else [pid], start, end, notes)
    if not written:
        raise HTTPException(status_code=409, detail="Invoice for this project and period already exists")
    db.commit()
    db.refresh(written[0])
    return _detail(written[0])


@router.post("/billing/invoices/run")
def make_monthly_invoices(user: AdminOrInternal, db: DB, year: int | None = None, month: int | None = None):
    """The invoices that are missing of all finished months, until the given one or the last one. Safe to repeat."""
    if (year is None) != (month is None):
        raise HTTPException(status_code=422, detail="year and month go together")
    end = this_month() if year is None else finished_month(year, month)[1]
    return invoice_finished_months(db, end)


# ── draft, issued, paid, void ────────────────────────────────────────────────

def _own_invoice(db: Session, user: dict, invoice_id: int) -> Invoice:
    inv = db.get(Invoice, invoice_id)
    if not inv or not (can_see(user, inv.project_id) or inv.project_id == f"domain:{user.get('domain_id')}" and user.get("domain_admin")):
        raise HTTPException(status_code=404, detail="Invoice not found")
    return inv


def _step(db: Session, user: dict, invoice_id: int, to: str) -> dict:
    lock(db, INVOICES)
    inv = _own_invoice(db, user, invoice_id)
    if inv.status not in STEPS[to]:
        raise HTTPException(status_code=409, detail=f"{inv.invoice_number} is {inv.status}; only an invoice that is {' or '.join(STEPS[to])} can become {to}")
    if to == "issued":
        if utc(inv.period_end) > now():
            raise HTTPException(status_code=409, detail=f"the period of {inv.invoice_number} is not over yet")
        pid = inv.project_id
        if _write_invoice(db, pid, visible_projects(user, pid[7:]) if pid.startswith("domain:") else [pid], utc(inv.period_start), utc(inv.period_end)):
            db.commit()
            raise HTTPException(status_code=409, detail=f"{inv.invoice_number} missed usage and is complete now, its total is {inv.currency} {inv.total:.2f}. "
                                                        f"The subtotal is {inv.subtotal:.2f}. Look at it and issue it again")
    inv.status = to
    setattr(inv, {"issued": "issued_at", "paid": "paid_at", "void": "voided_at"}[to], now())
    db.commit()
    return _detail(inv)


@router.post("/billing/invoices/{invoice_id}/issue", response_model=InvoiceDetailOut)
def issue_invoice(user: Annotated[dict, Depends(policy.require("billing:invoice:issue"))], invoice_id: int, db: DB):
    """From here on it does not change."""
    return _step(db, user, invoice_id, "issued")


@router.post("/billing/invoices/{invoice_id}/pay", response_model=InvoiceDetailOut)
def pay_invoice(user: Annotated[dict, Depends(policy.require("billing:invoice:pay"))], invoice_id: int, db: DB):
    """Note that it was paid."""
    return _step(db, user, invoice_id, "paid")


@router.post("/billing/invoices/{invoice_id}/void", response_model=InvoiceDetailOut)
def void_invoice(user: Annotated[dict, Depends(policy.require("billing:invoice:void"))], invoice_id: int, db: DB):
    """It counts no more. Its period gets a new invoice only on request."""
    return _step(db, user, invoice_id, "void")


# ── reading them ─────────────────────────────────────────────────────────────

def _detail(inv: Invoice) -> dict:
    out = {c.name: getattr(inv, c.name) for c in Invoice.__table__.columns}
    return {**out, "items": [{c.name: getattr(i, c.name) for c in InvoiceItem.__table__.columns} for i in inv.items]}


@router.get("/billing/invoices", response_model=list[InvoiceOut])
def list_invoices(
    user: CurrentUser, db: DB, project_id: str | None = None, status: str | None = None, domain_id: str | None = None,
    limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0),
):
    q = select(Invoice)
    domain_id = domain_default(user, domain_id, project_id)
    ids = visible_ids(user, project_id, domain_id)
    if ids is not None:
        # a domain's consolidated invoice is stored as project "domain:<id>"
        q = q.where(Invoice.project_id.in_(ids + [f"domain:{domain_id}"] if domain_id and may_use_domain(user, domain_id) else ids))
    if status:
        q = q.where(Invoice.status == status)
    q = q.order_by(Invoice.created_at.desc(), Invoice.id.desc()).limit(limit).offset(offset)
    return db.execute(q).scalars().all()


@router.get("/billing/invoices/{invoice_id}", response_model=InvoiceDetailOut)
def get_invoice(user: CurrentUser, invoice_id: int, db: DB):
    return _detail(_own_invoice(db, user, invoice_id))


PAGE = Environment(autoescape=True).from_string((Path(__file__).parent / "invoice.html").read_text())   # names are what users typed


PDF_LINES = 500   # some 8 seconds on a small controller, and 130 MB; both grow with the number of lines


@router.post("/billing/invoices/{invoice_id}/pdf")
def generate_invoice_pdf(user: CurrentUser, invoice_id: int, db: DB):
    inv = _own_invoice(db, user, invoice_id)
    html = PAGE.render(invoice=inv, money=lambda n: f"{inv.currency} {n:,.2f}", number=lambda n: f"{n:,.4f}".rstrip("0").rstrip("."))
    if not WEASYPRINT_AVAILABLE:
        return {"invoice_id": invoice_id, "html": html, "note": "weasyprint not available, returning HTML"}
    if len(inv.items) > PDF_LINES:
        return {"invoice_id": invoice_id, "html": html, "note": f"more than {PDF_LINES} lines, returning HTML"}
    pdf_bytes = HTML(string=html, url_fetcher=URLFetcher(allowed_protocols=())).write_pdf()   # an invoice loads nothing
    return {"invoice_id": invoice_id, "pdf_base64": base64.b64encode(pdf_bytes).decode()}


@router.get("/billing/invoices/{invoice_id}/csv")
def invoice_csv(user: CurrentUser, invoice_id: int, db: DB):
    """The lines, without the tax."""
    inv, out = _own_invoice(db, user, invoice_id), io.StringIO()
    rows = csv.writer(out)
    of_invoice, of_item = ("invoice_number", "project_id", "period_start", "period_end", "status", "currency"), ("resource_type", "resource_id", "description", "quantity", "unit", "rate_per_unit", "total")
    rows.writerow([*of_invoice, *of_item])
    for item in inv.items:
        values = [getattr(inv, c) for c in of_invoice] + [getattr(item, c) for c in of_item]
        # a spreadsheet runs what begins like a formula
        rows.writerow(["" if v is None else v.isoformat() if isinstance(v, datetime) else "'" + v if isinstance(v, str) and v[:1] in "=+-@\t\r" and v else v for v in values])
    return Response(out.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{inv.invoice_number}.csv"'})
