"""Prices and their history, and the currency and tax of the cloud."""
import logging
import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from shared import policy
from shared.auth_middleware import CurrentUser
from shared.domain import visible_projects
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from .common import this_month
from .db import DB, PRICES, lock
from .models import Rate, RatingSheet, Settings, now, utc

log = logging.getLogger("billing-api")
router = APIRouter()

Money = Annotated[Decimal, Field(ge=0, le=10 ** 9, decimal_places=4)]
Unit = Annotated[str, StringConstraints(min_length=1, max_length=32)]
Currency = Annotated[str, StringConstraints(pattern="^[A-Z]{3}$")]
Text = Annotated[str, StringConstraints(max_length=255)]
TaxRate = Annotated[Decimal, Field(ge=0, le=1, decimal_places=4)]


class Tier(BaseModel):
    model_config = ConfigDict(extra="forbid")
    up_to: Annotated[Decimal, Field(gt=0, le=10 ** 12, decimal_places=4, description="average amount over the month: 100 = 100 GB for the whole month")]
    rate: Money


class _Price(BaseModel):
    """What POST and PATCH share."""
    model_config = ConfigDict(extra="forbid")
    tiers: Annotated[list[Tier], Field(max_length=20)] | None = Field(None, description="prices of the first amounts of a project each month; rate_per_unit is for the rest")
    valid_from: AwareDatetime | None = Field(None, description="now when left out; at the earliest the beginning of this month")

    @field_validator("tiers")
    @classmethod
    def _ascending(cls, tiers):
        if tiers and any(b.up_to <= a.up_to for a, b in zip(tiers, tiers[1:])):
            raise ValueError("each tier has to end above the one before")
        return tiers


class RatingSheetIn(_Price):
    resource_type: Annotated[str, StringConstraints(pattern="^[a-z][a-z0-9_]{0,31}$")]
    unit: Unit
    rate_per_unit: Money
    project_id: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = Field(None, description="only for this project")
    volume_type: Annotated[str, StringConstraints(min_length=1, max_length=255)] | None = Field(None, description="only for volumes of this type")
    currency: Currency | None = None
    description: Text | None = None
    is_active: bool = True

    @model_validator(mode="after")
    def _volumes_only(self):
        if self.volume_type and self.resource_type != "volume":
            raise ValueError("volume_type is for the resource type volume")
        return self


class RatingSheetPatch(_Price):
    resource_type: str | None = None
    unit: Unit = None
    rate_per_unit: Money = None
    currency: Currency | None = None
    description: Text | None = None
    is_active: bool = None


class RateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    valid_from: datetime
    rate_per_unit: Decimal
    tiers: list[dict] | None
    is_active: bool


class RatingSheetOut(BaseModel):
    id: int
    resource_type: str
    project_id: str | None
    volume_type: str | None
    unit: str
    rate_per_unit: Decimal
    tiers: list[dict] | None
    currency: str
    description: str | None
    is_active: bool
    created_at: datetime
    upcoming: list[RateOut]


class SettingsPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    currency: Currency = None
    tax_rate: TaxRate = None


# ── the settings of the cloud ────────────────────────────────────────────────

def cloud(db: Session) -> Settings:
    """The settings. The first ones: billing_currency and billing_tax_rate of billing.conf, else the currency that the active prices have."""
    found = db.get(Settings, 1)
    if not found:
        used = set(db.scalars(select(RatingSheet.currency).where(RatingSheet.is_active == True)))
        currency = os.getenv("BILLING_CURRENCY") or (next(iter(used)) if len(used) == 1 else "IDR")
        tax = Decimal(os.getenv("BILLING_TAX_RATE", "0.11"))
        if not re.fullmatch("[A-Z]{3}", currency) or not 0 <= tax <= 1:
            raise RuntimeError("billing_currency has to be three capital letters and billing_tax_rate from 0 to 1 (0.11 is 11%)")
        if used - {currency}:
            log.warning("the prices had more than one currency; their numbers count as %s now, check them", currency)
        found = Settings(id=1, currency=currency, tax_rate=tax)
        db.add(found)
        db.execute(update(RatingSheet).values(currency=currency))
        db.flush()
    return found


def _settings_out(s: Settings) -> dict:
    return {"currency": s.currency, "tax_rate": f"{s.tax_rate:.4f}"}


@router.get("/billing/settings")
def get_settings(user: CurrentUser, db: DB):
    return _settings_out(cloud(db))


@router.patch("/billing/settings")
def update_settings(user: Annotated[dict, Depends(policy.require("billing:settings:update"))], data: SettingsPatch, db: DB):
    """For the invoices made from now on. A new currency converts nothing: the prices keep their numbers."""
    lock(db, PRICES)
    found = cloud(db)
    for name, value in data.model_dump(exclude_unset=True).items():
        setattr(found, name, value)
    db.execute(update(RatingSheet).values(currency=found.currency))
    db.commit()
    return _settings_out(found)


# ── prices ───────────────────────────────────────────────────────────────────

def _history(db: Session, sheets: list[int]) -> dict[int, list[Rate]]:
    """The rates of each sheet, ascending."""
    out: dict[int, list[Rate]] = {s: [] for s in sheets}
    for r in db.scalars(select(Rate).where(Rate.sheet_id.in_(sheets)).order_by(Rate.valid_from, Rate.id)):
        out[r.sheet_id].append(r)
    return out


def _current(rates: list[Rate], at: datetime) -> Rate | None:
    return next((r for r in reversed(rates) if utc(r.valid_from) <= at), None)


def _out(sheet: RatingSheet, rates: list[Rate], at: datetime) -> dict:
    is_now = _current(rates, at)
    upcoming = [r for r in rates if utc(r.valid_from) > at]
    shown = is_now or upcoming[0]
    return {**{c.name: getattr(sheet, c.name) for c in RatingSheet.__table__.columns}, "rate_per_unit": shown.rate_per_unit, "tiers": shown.tiers,
            "is_active": bool(is_now and is_now.is_active), "upcoming": upcoming}


def _one(db: Session, sheet: RatingSheet) -> dict:
    return _out(sheet, _history(db, [sheet.id])[sheet.id], now())


def _visible(db: Session, user: dict, sheet_id: int) -> RatingSheet:
    sheet = db.get(RatingSheet, sheet_id)
    projects = visible_projects(user) if sheet and sheet.project_id else None
    if not sheet or projects is not None and sheet.project_id not in projects:
        raise HTTPException(status_code=404, detail="Rating sheet not found")
    return sheet


def _own_currency(db: Session, currency: str | None) -> str:
    own = cloud(db).currency
    if currency not in (None, own):
        raise HTTPException(status_code=422, detail=f"prices are in {own}, the currency of the cloud (PATCH /billing/settings)")
    return own


def _add_rate(db: Session, sheet: RatingSheet, values: dict, tiers: list[dict] | None, valid_from: datetime | None) -> None:
    """The price of the sheet from then on, until one that is planned already for later."""
    current, start = now(), this_month()
    since = utc(valid_from).astimezone(timezone.utc) if valid_from else current
    if since < start:
        raise HTTPException(status_code=422, detail=f"valid_from is before {start:%Y-%m-%d}: the invoices of finished months are made")
    if values["is_active"]:
        same = db.scalars(select(RatingSheet).where(
            RatingSheet.id != sheet.id, RatingSheet.resource_type == sheet.resource_type, RatingSheet.project_id.is_not_distinct_from(sheet.project_id),
            RatingSheet.volume_type.is_not_distinct_from(sheet.volume_type))).all()
        for other, rates in _history(db, [s.id for s in same]).items():
            is_now = _current(rates, current)
            if any(r.is_active for r in rates if r is is_now or utc(r.valid_from) > current):
                raise HTTPException(status_code=409, detail=f"there is already a price for this: rating sheet {other}. Change that one, or make it inactive")
    db.execute(delete(Rate).where(Rate.sheet_id == sheet.id, Rate.valid_from >= since, Rate.valid_from <= max(since, current))
               .execution_options(synchronize_session=False))
    db.add(Rate(sheet_id=sheet.id, valid_from=since, rate_per_unit=values["rate_per_unit"], is_active=values["is_active"], tiers=tiers))
    sheet.rate_per_unit, sheet.is_active = values["rate_per_unit"], values["is_active"]


def _stored(tiers: list[dict] | None) -> list[dict] | None:
    return [{k: format(v.normalize(), "f") for k, v in t.items()} for t in tiers] if tiers else None


@router.post("/billing/rating-sheets", response_model=RatingSheetOut, status_code=status.HTTP_201_CREATED)
def create_rating_sheet(user: Annotated[dict, Depends(policy.require("billing:rating-sheet:create"))], data: RatingSheetIn, db: DB):
    lock(db, PRICES)
    values = data.model_dump(exclude={"tiers", "valid_from", "currency"})
    sheet = RatingSheet(**values, currency=_own_currency(db, data.currency))
    db.add(sheet)
    db.flush()
    _add_rate(db, sheet, values, _stored(data.model_dump()["tiers"]), data.valid_from)
    db.commit()
    return _one(db, sheet)


@router.get("/billing/rating-sheets", response_model=list[RatingSheetOut])
def list_rating_sheets(
    user: CurrentUser, db: DB, active_only: bool = True, resource_type: str | None = None, project_id: str | None = None,
    limit: int = Query(100, ge=1, le=1000), offset: int = Query(0, ge=0),
):
    """The general prices, and those for the projects that the caller sees."""
    q = select(RatingSheet).order_by(RatingSheet.id)
    if (projects := visible_projects(user)) is not None:
        q = q.where(RatingSheet.project_id.is_(None) | RatingSheet.project_id.in_(projects))
    if resource_type:
        q = q.where(RatingSheet.resource_type == resource_type)
    if project_id:
        q = q.where(RatingSheet.project_id == project_id)
    sheets, at = db.scalars(q).all(), now()
    rates = _history(db, [s.id for s in sheets])
    found = [_out(s, rates[s.id], at) for s in sheets]
    return [s for s in found if s["is_active"] or not active_only][offset:offset + limit]


@router.get("/billing/rating-sheets/{sheet_id}", response_model=RatingSheetOut)
def get_rating_sheet(user: CurrentUser, sheet_id: int, db: DB):
    return _one(db, _visible(db, user, sheet_id))


@router.patch("/billing/rating-sheets/{sheet_id}", response_model=RatingSheetOut)
def update_rating_sheet(user: Annotated[dict, Depends(policy.require("billing:rating-sheet:update"))], sheet_id: int, data: RatingSheetPatch, db: DB):
    """A new price counts from `valid_from` on; what was used before keeps its price."""
    lock(db, PRICES)
    sheet = _visible(db, user, sheet_id)
    if data.resource_type not in (None, sheet.resource_type):
        raise HTTPException(status_code=422, detail="the resource type of a price does not change; make a new one")
    _own_currency(db, data.currency)
    change: dict[str, Any] = data.model_dump(exclude_unset=True)
    for name in {"unit", "description"} & change.keys():
        setattr(sheet, name, change[name])
    if {"rate_per_unit", "is_active", "tiers", "valid_from"} & change.keys():
        rates = _history(db, [sheet.id])[sheet.id]
        was = _current(rates, utc(data.valid_from) if data.valid_from else now()) or rates[0]
        values = {name: change.get(name, getattr(was, name)) for name in ("rate_per_unit", "is_active")}
        _add_rate(db, sheet, values, _stored(change["tiers"]) if "tiers" in change else was.tiers, data.valid_from)
    db.commit()
    return _one(db, sheet)


@router.get("/billing/rating-sheets/{sheet_id}/rates", response_model=list[RateOut])
def list_rates(user: CurrentUser, sheet_id: int, db: DB):
    """What it cost and will cost, the newest first."""
    return _history(db, [_visible(db, user, sheet_id).id])[sheet_id][::-1]


@router.delete("/billing/rating-sheets/{sheet_id}/rates/{rate_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_rate(user: Annotated[dict, Depends(policy.require("billing:rate:delete"))], sheet_id: int, rate_id: int, db: DB):
    """Take back a price that is planned."""
    lock(db, PRICES)
    sheet = _visible(db, user, sheet_id)
    rate = db.get(Rate, rate_id)
    if not rate or rate.sheet_id != sheet.id:
        raise HTTPException(status_code=404, detail="Rate not found")
    if utc(rate.valid_from) <= now():
        raise HTTPException(status_code=409, detail="this price counts already; set a new one instead")
    db.delete(rate)
    db.flush()
    if not db.scalar(select(Rate.id).where(Rate.sheet_id == sheet.id).limit(1)):
        db.delete(sheet)
    db.commit()
