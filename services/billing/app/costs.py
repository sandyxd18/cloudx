"""What usage costs: segments priced with the rates of their time, and the records that bring their own price."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .models import Collection, Rate, RatingSheet, Segment, UsageRecord, utc

CENT = Decimal("0.0001")
HOUR = Decimal(3_600_000_000)   # in microseconds


def hours(start: datetime, end: datetime) -> Decimal:
    return Decimal((end - start) // timedelta(microseconds=1)) / HOUR


class Rates:
    """The price of each type at each time."""

    def __init__(self, db: Session):
        self.sheets = db.scalars(select(RatingSheet).order_by(RatingSheet.id)).all()
        self.rows = defaultdict(list)
        for r in db.scalars(select(Rate).order_by(Rate.valid_from, Rate.id)):
            self.rows[r.sheet_id].append((utc(r.valid_from), r.rate_per_unit if r.is_active else None))
        self._of: dict[str, list] = {}

    def of(self, resource_type: str) -> list[tuple[datetime, Decimal | None, str]]:
        """(from, rate or None, unit), ascending; each until the next one. The newest active sheet of the type counts, and
        for an ALB or NLB without one that of load_balancer."""
        if resource_type not in self._of:
            names = [resource_type] + (["load_balancer"] if resource_type.startswith("load_balancer_") else [])
            sheets = [s for name in names for s in reversed(self.sheets) if s.resource_type == name]
            found: list = []
            for at in sorted({at for s in sheets for at, _ in self.rows[s.id]}):
                now = ((next((rate for since, rate in reversed(self.rows[s.id]) if since <= at), None), s.unit) for s in sheets)
                rate, unit = next(((r, u) for r, u in now if r is not None), (None, sheets[0].unit))
                if not found or found[-1][1:] != (rate, unit):
                    found.append((at, rate, unit))
            self._of[resource_type] = found
        return self._of[resource_type]

    def pieces(self, resource_type: str, start: datetime, end: datetime):
        """[start, end) cut where the rate changes: (from, to, rate or None, unit)."""
        steps = self.of(resource_type)
        if not steps or start < steps[0][0]:
            first = min(end, steps[0][0]) if steps else end
            yield start, first, None, "hour"
            start = first
        for i, (since, rate, unit) in enumerate(steps):
            a, b = max(start, since), min(end, steps[i + 1][0]) if i + 1 < len(steps) else end
            if a < b:
                yield a, b, rate, unit


@dataclass
class Line:
    """What a resource used of a type at one rate. rate None: the type has no price, the usage is only shown."""
    project_id: str
    resource_type: str
    resource_id: str | None
    unit: str
    rate_per_unit: Decimal | None
    resource_name: str | None = None
    quantity: Decimal = Decimal(0)
    total: Decimal = Decimal(0)
    first: datetime | None = None
    last: datetime | None = None

    def add(self, quantity, total, first, last, name=None) -> None:
        self.quantity += quantity
        self.total += total
        self.first = min(self.first or first, first)
        self.last = max(self.last or last, last)
        self.resource_name = name or self.resource_name


def _segments(db: Session, projects: list[str] | None, start: datetime, end: datetime):
    """(project, type, id, name, amount, from, to) of the segments inside [start, end), as far as the collections know."""
    s = Segment
    seen = {c.kind: utc(c.seen_at) for c in db.scalars(select(Collection))}
    q = select(s.kind, s.project_id, s.resource_type, s.resource_id, s.resource_name, s.amount, s.started_at, s.ended_at).where(
        s.started_at < end, or_(s.ended_at.is_(None), s.ended_at > start)).order_by(s.started_at, s.id)
    if projects is not None:
        q = q.where(s.project_id.in_(projects))
    for kind, project, rtype, rid, name, amount, began, ended in db.execute(q):
        a, b = max(utc(began), start), min(utc(ended) if ended else seen.get(kind, start), end)
        if a < b:
            yield project, rtype, rid, name, amount, a, b


def _priced(rates: Rates, rtype: str, amount: Decimal, start: datetime, end: datetime):
    for a, b, rate, unit in rates.pieces(rtype, start, end):
        quantity = (amount * hours(a, b)).quantize(CENT)
        yield a, b, rate, unit, quantity, (quantity * rate).quantize(CENT) if rate is not None else Decimal(0)


def lines(db: Session, projects: list[str] | None, start: datetime, end: datetime) -> list[Line]:
    """All usage in [start, end), one line for each resource, type and rate. `projects` None: of the whole cloud. A
    record counts whole in the period that it starts in."""
    u, found = UsageRecord, {}

    def line(*key) -> Line:
        return found.setdefault(key, Line(*key))

    q = select(u.project_id, u.resource_type, u.resource_id, u.unit, u.rate_per_unit, func.sum(u.quantity), func.sum(u.total_cost),
               func.min(u.period_start), func.max(u.period_end)).where(u.period_start >= start, u.period_start < end).group_by(
        u.project_id, u.resource_type, u.resource_id, u.unit, u.rate_per_unit)
    if projects is not None:
        q = q.where(u.project_id.in_(projects))
    for *key, quantity, total, first, last in db.execute(q):
        line(*key).add(quantity, total, utc(first), utc(last))
    rates = Rates(db)
    for project, rtype, rid, name, amount, began, ended in _segments(db, projects, start, end):
        for a, b, rate, unit, quantity, cost in _priced(rates, rtype, amount, began, ended):
            line(project, rtype, rid, unit, rate).add(quantity, cost, a, b, name)
    return sorted(found.values(), key=lambda x: (x.project_id, x.resource_type, x.resource_id or "", x.first))


def by_project(db: Session, start: datetime, end: datetime) -> dict[str, Decimal]:
    """The cost of each project that has usage with a price in [start, end); the same sums as lines()."""
    u = UsageRecord
    out = defaultdict(Decimal, {p: Decimal(c) for p, c in db.execute(select(u.project_id, func.sum(u.total_cost)).where(
        u.period_start >= start, u.period_start < end).group_by(u.project_id))})
    rates = Rates(db)
    for project, rtype, _, _, amount, began, ended in _segments(db, None, start, end):
        for *_, rate, _, _, cost in _priced(rates, rtype, amount, began, ended):
            if rate is not None:
                out[project] += cost
    return dict(out)


def first_usage(db: Session) -> datetime | None:
    found = [utc(t) for t in (db.scalar(select(func.min(UsageRecord.period_start))), db.scalar(select(func.min(Segment.started_at)))) if t]
    return min(found, default=None)
