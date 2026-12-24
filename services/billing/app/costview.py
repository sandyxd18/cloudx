"""What a month costs: until now, per day, type, project and resource, and what it will cost if everything stays as it is."""
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from shared import policy

from . import costs, prices
from .common import asked_projects, domain_default, month_range
from .db import DB
from .models import now

router = APIRouter()


class Before(BaseModel):
    period_start: datetime
    total: Decimal
    same_time: Decimal | None   # until the same time of the month


class Day(BaseModel):
    date: date
    total: Decimal
    by_type: dict[str, Decimal]


class OfType(BaseModel):
    resource_type: str
    unit: str
    quantity: Decimal
    cost: Decimal | None        # None: only measured, it has no price


class OfProject(BaseModel):
    project_id: str
    cost: Decimal


class OfResource(BaseModel):
    project_id: str
    resource_id: str | None
    resource_name: str | None
    types: list[str]
    cost: Decimal


class Costs(BaseModel):
    project_id: str | None
    domain_id: str | None
    currency: str
    period_start: datetime
    period_end: datetime
    until: datetime
    total: Decimal
    forecast: Decimal | None    # None: the month is over
    previous: Before
    days: list[Day]
    by_type: list[OfType]
    by_project: list[OfProject]
    resources: list[OfResource]


@router.get("/billing/costs", response_model=Costs)
def month_costs(
    user: Annotated[dict, Depends(policy.require("billing:cost:show"))], db: DB, project_id: str | None = None, domain_id: str | None = None,
    year: Annotated[int | None, Query(ge=2000, le=9000)] = None, month: int | None = None,
    top: Annotated[int, Query(ge=1, le=1000, description="so many resources, those that cost most")] = 20,
):
    """Of this month, or of `year` and `month`; without tax. One project, one domain, or everything that the caller sees."""
    if (year is None) != (month is None):
        raise HTTPException(status_code=422, detail="year and month go together")
    at = now()
    start, end = month_range(year or at.year, month or at.month)
    if start > at:
        raise HTTPException(status_code=422, detail=f"{year}-{month:02d} has not begun")
    domain_id = domain_default(user, domain_id, project_id)
    projects = asked_projects(user, project_id, domain_id)
    until, last = min(at, end), (start - timedelta(days=1)).replace(day=1)

    def total(a: datetime, b: datetime, going_on: bool = False) -> Decimal:
        return sum(costs.by_project(db, a, b, projects, going_on).values(), Decimal(0))

    types, owners, resources = {}, defaultdict(Decimal), {}
    for u in costs.lines(db, projects, start, until):
        t = types.setdefault((u.resource_type, u.unit), OfType(resource_type=u.resource_type, unit=u.unit, quantity=Decimal(0), cost=None))
        t.quantity += u.quantity
        if u.rate_per_unit is None:
            continue
        t.cost = (t.cost or 0) + u.total
        owners[u.project_id] += u.total
        r = resources.setdefault((u.project_id, u.resource_id or f"type {u.resource_type}"), OfResource(
            project_id=u.project_id, resource_id=u.resource_id, resource_name=None, types=[], cost=Decimal(0)))
        r.cost += u.total
        r.resource_name = u.resource_name or r.resource_name
        r.types = sorted({*r.types, u.resource_type})
    days, spent = [], costs.by_day(db, projects, start, until)
    for i in range(-((start - until) // timedelta(days=1))):   # a day that began counts
        day = (start + timedelta(days=i)).date()
        days.append(Day(date=day, total=sum(spent.get(day, {}).values(), Decimal(0)), by_type=spent.get(day, {})))
    running = at < end
    return Costs(
        project_id=project_id, domain_id=domain_id, currency=prices.cloud(db).currency, period_start=start, period_end=end, until=until,
        total=sum(owners.values(), Decimal(0)), forecast=total(start, end, True) if running else None,
        previous=Before(period_start=last, total=total(last, start), same_time=total(last, min(last + (until - start), start)) if running else None),
        days=days, by_type=sorted(types.values(), key=lambda t: (-(t.cost if t.cost is not None else -1), t.resource_type)),
        by_project=sorted((OfProject(project_id=p, cost=c) for p, c in owners.items()), key=lambda p: (-p.cost, p.project_id)),
        resources=sorted(resources.values(), key=lambda r: (-r.cost, r.resource_id or ""))[:top],
    )
