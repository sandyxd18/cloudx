"""What usage costs: segments priced with the rates of their time, and the records that bring their own price."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import NamedTuple

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .models import Collection, Rate, RatingSheet, Segment, UsageRecord, utc

CENT = Decimal("0.0001")
HOUR = Decimal(3_600_000_000)   # in microseconds


def hours(start: datetime, end: datetime) -> Decimal:
    return Decimal((end - start) // timedelta(microseconds=1)) / HOUR


class Price(NamedTuple):
    rate: Decimal | None                            # None: not charged
    unit: str
    tiers: tuple[tuple[Decimal, Decimal], ...] = () # (up to, rate) before `rate`
    scope: tuple = ()                               # what shares the tiers of a project


class Rates:
    """The price of each type at each time."""

    def __init__(self, db: Session):
        self.sheets = defaultdict(list)   # the newest first: 1.0 allowed more than one
        for s in db.scalars(select(RatingSheet).order_by(RatingSheet.id.desc())):
            self.sheets[s.project_id, s.volume_type, s.resource_type].append(s)
        self.rows = defaultdict(list)
        for r in db.scalars(select(Rate).order_by(Rate.valid_from, Rate.id)):
            tiers = tuple((Decimal(x["up_to"]), Decimal(x["rate"])) for x in r.tiers or ())
            self.rows[r.sheet_id].append((utc(r.valid_from), r.rate_per_unit if r.is_active else None, tiers))
        self.tiered = any(tiers for rows in self.rows.values() for _, _, tiers in rows)
        self._of: dict[tuple, list] = {}

    def of(self, resource_type: str, project: str | None = None, volume_type: str | None = None) -> list[tuple[datetime, Price]]:
        """(from, price), ascending; each until the next one. The most specific active sheet counts: for the project and
        the volume type, for the project, for the volume type, for all. An ALB or NLB without a price takes that of load_balancer."""
        key = (resource_type, project, volume_type)
        if key not in self._of:
            names = [resource_type] + (["load_balancer"] if resource_type.startswith("load_balancer_") else [])
            scopes = dict.fromkeys([(project, volume_type), (project, None), (None, volume_type), (None, None)])
            sheets = [s for scope in scopes for name in names for s in self.sheets.get((*scope, name), ())]
            found: list = []
            for at in sorted({row[0] for s in sheets for row in self.rows[s.id]}):
                now = ((s, next((row for row in reversed(self.rows[s.id]) if row[0] <= at), None)) for s in sheets)
                price = next((Price(row[1], s.unit, row[2], (s.project_id, s.volume_type, s.resource_type)) for s, row in now if row and row[1] is not None),
                             Price(None, sheets[-1].unit))
                if not found or found[-1][1] != price:
                    found.append((at, price))
            self._of[key] = found
        return self._of[key]

    def pieces(self, resource_type: str, project: str, volume_type: str | None, start: datetime, end: datetime):
        """[start, end) cut where the price changes: (from, to, price)."""
        steps = self.of(resource_type, project, volume_type)
        if not steps or start < steps[0][0]:
            first = min(end, steps[0][0]) if steps else end
            yield start, first, Price(None, "hour")
            start = first
        for i, (since, price) in enumerate(steps):
            a, b = max(start, since), min(end, steps[i + 1][0]) if i + 1 < len(steps) else end
            if a < b:
                yield a, b, price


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


def _segments(db: Session, projects: list[str] | None, start: datetime, end: datetime, going_on: bool):
    """(project, type, id, name, volume type, amount, from, to) of the segments inside [start, end), as far as the collections know.
    `going_on`: what is there now stays until `end`."""
    s = Segment
    seen = {c.kind: utc(c.seen_at) for c in db.scalars(select(Collection))}
    q = select(s.kind, s.project_id, s.resource_type, s.resource_id, s.resource_name, s.volume_type, s.amount, s.started_at, s.ended_at).where(
        s.started_at < end, or_(s.ended_at.is_(None), s.ended_at > start)).order_by(s.started_at, s.id)
    if projects is not None:
        q = q.where(s.project_id.in_(projects))
    for kind, *of, began, ended in db.execute(q):
        a, b = max(utc(began), start), min(utc(ended) if ended else end if going_on else seen.get(kind, start), end)
        if a < b:
            yield *of, a, b


def _month(at: datetime) -> tuple[datetime, datetime]:
    start = at.astimezone(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start, (start + timedelta(days=32)).replace(day=1)


def _through_tiers(price: Price, whole: Decimal, used: Decimal, quantity: Decimal):
    """`quantity` cut at the tiers, after `used`: (quantity, rate). `whole`: the hours of the month."""
    for up_to, rate in price.tiers:
        part = min(quantity, up_to * whole - used)
        if part > 0:
            yield part, rate
            used, quantity = used + part, quantity - part
    if quantity > 0:
        yield quantity, price.rate


def _by_day(a: datetime, b: datetime, quantity: Decimal):
    """[a, b) and what was used in it, cut at midnight UTC: (from, to, quantity). The quantities add up."""
    rest, whole = quantity, hours(a, b)
    while (midnight := a.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)) < b:
        part = (quantity * hours(a, midnight) / whole).quantize(CENT)
        yield a, midnight, part
        a, rest = midnight, rest - part
    yield a, b, rest


def _priced(db: Session, projects: list[str] | None, start: datetime, end: datetime, going_on: bool = False, daily: bool = False):
    """The segments in [start, end) with their price: (project, type, id, name, unit, rate, quantity, cost, from, to).
    Tiers begin anew each month and fill in the order of time, so days add up to their month. `daily`: cut at midnight."""
    cut = _by_day if daily else lambda a, b, quantity: ((a, b, quantity),)
    rates, tiered = Rates(db), []
    since = _month(start)[0] if rates.tiered else start
    for project, rtype, rid, name, vtype, amount, began, ended in _segments(db, projects, since, end, going_on):
        for a, b, price in rates.pieces(rtype, project, vtype, began, ended):
            if price.tiers:
                while a < b:   # what was used before `start` counts too
                    to = min(b, _month(a)[1], start if a < start else b)
                    for x, y, quantity in cut(a, to, (amount * hours(a, to)).quantize(CENT)):
                        tiered.append((x, rtype, rid, y, project, name, quantity, price))
                    a = to
            elif (a := max(a, start)) < b:
                for x, y, quantity in cut(a, b, (amount * hours(a, b)).quantize(CENT)):
                    yield project, rtype, rid, name, price.unit, price.rate, quantity, (quantity * price.rate).quantize(CENT) if price.rate is not None else Decimal(0), x, y
    used = defaultdict(Decimal)
    for a, rtype, rid, b, project, name, quantity, price in sorted(tiered, key=lambda x: x[:4]):
        month = _month(a)
        key = (project, month[0], price.scope)
        if a >= start:
            for part, rate in _through_tiers(price, hours(*month), used[key], quantity):
                yield project, rtype, rid, name, price.unit, rate, part, (part * rate).quantize(CENT), a, b
        used[key] += quantity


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
    for project, rtype, rid, name, unit, rate, quantity, cost, a, b in _priced(db, projects, start, end):
        line(project, rtype, rid, unit, rate).add(quantity, cost, a, b, name)
    return sorted(found.values(), key=lambda x: (x.project_id, x.resource_type, x.resource_id or "", x.first))


def by_project(db: Session, start: datetime, end: datetime, projects: list[str] | None = None, going_on: bool = False) -> dict[str, Decimal]:
    """The cost of each project that has usage with a price in [start, end); the same sums as lines(). `going_on`: as a
    forecast, what is there now stays until `end`."""
    u = UsageRecord
    q = select(u.project_id, func.sum(u.total_cost)).where(u.period_start >= start, u.period_start < end).group_by(u.project_id)
    if projects is not None:
        q = q.where(u.project_id.in_(projects))
    out = defaultdict(Decimal, {p: Decimal(c) for p, c in db.execute(q)})
    for project, _, _, _, _, rate, _, cost, _, _ in _priced(db, projects, start, end, going_on):
        if rate is not None:
            out[project] += cost
    return dict(out)


def by_day(db: Session, projects: list[str] | None, start: datetime, end: datetime) -> dict[date, dict[str, Decimal]]:
    """The cost of each type on each day (UTC) of [start, end) that has any."""
    u, out = UsageRecord, defaultdict(lambda: defaultdict(Decimal))
    q = select(u.period_start, u.resource_type, func.sum(u.total_cost)).where(u.period_start >= start, u.period_start < end).group_by(u.period_start, u.resource_type)
    if projects is not None:
        q = q.where(u.project_id.in_(projects))
    for at, rtype, cost in db.execute(q):
        out[utc(at).astimezone(timezone.utc).date()][rtype] += cost
    for _, rtype, _, _, _, rate, _, cost, a, _ in _priced(db, projects, start, end, daily=True):
        if rate is not None:
            out[a.astimezone(timezone.utc).date()][rtype] += cost
    return out


def first_usage(db: Session) -> datetime | None:
    found = [utc(t) for t in (db.scalar(select(func.min(UsageRecord.period_start))), db.scalar(select(func.min(Segment.started_at)))) if t]
    return min(found, default=None)
