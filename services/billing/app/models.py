"""The tables of billing-api."""
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import JSON, BigInteger, Boolean, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

BIG = BigInteger().with_variant(Integer, "sqlite")
ALWAYS = datetime(1970, 1, 1, tzinfo=timezone.utc)   # a rate that was there before rates had a history


def now() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return str(uuid.uuid4())


def utc(v: datetime) -> datetime:
    """SQLite gives times without a zone."""
    return v if v.tzinfo else v.replace(tzinfo=timezone.utc)


class Base(DeclarativeBase):
    pass


class Settings(Base):
    """Of the whole cloud, one row. Each invoice has a copy of its time."""
    __tablename__ = "billing_settings"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    tax_rate: Mapped[Decimal] = mapped_column(Numeric(5, 4), nullable=False)


class RatingSheet(Base):
    """What has a price: a type, or a type for one project or one volume type. The prices are in Rate; rate_per_unit and
    is_active here are what was last set."""
    __tablename__ = "billing_rating_sheets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    resource_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    project_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    volume_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    unit: Mapped[str] = mapped_column(String(32), nullable=False)
    rate_per_unit: Mapped[Decimal] = mapped_column(Numeric(15, 4), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="IDR")
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Rate(Base):
    """The price of a rating sheet from `valid_from` until its next row. `tiers` come before rate_per_unit: [{"up_to", "rate"}],
    "up_to" as the average amount of a project over the month."""
    __tablename__ = "billing_rates"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sheet_id: Mapped[int] = mapped_column(Integer, ForeignKey("billing_rating_sheets.id", ondelete="CASCADE"), nullable=False, index=True)
    valid_from: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    rate_per_unit: Mapped[Decimal] = mapped_column(Numeric(15, 4), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False)
    tiers: Mapped[list | None] = mapped_column(JSON(none_as_null=True), nullable=True)


class Segment(Base):
    """A resource used `amount` of a type (2 vCPUs, 40 GB) from `started_at` until `ended_at`. While that is null it still
    does, as far as the last collection of its kind knows. A change of the amount or the project ends it and begins another."""
    __tablename__ = "billing_segments"
    __table_args__ = (
        Index("uq_billing_segments_open", "resource_type", "resource_id", unique=True,
              postgresql_where=text("ended_at IS NULL"), sqlite_where=text("ended_at IS NULL")),
        Index("ix_billing_segments_project", "project_id", "started_at"),
        Index("ix_billing_segments_ended", "ended_at"),
    )
    id: Mapped[int] = mapped_column(BIG, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(32), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    volume_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Collection(Base):
    """When all resources of a kind were last seen."""
    __tablename__ = "billing_collections"
    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class UsageRecord(Base):
    """Usage with a price of its own: what an admin adds, and what billing-worker of 1.0 recorded each hour."""
    __tablename__ = "billing_usage_records"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    resource_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    resource_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    quantity: Mapped[Decimal] = mapped_column(Numeric(15, 4), nullable=False)
    unit: Mapped[str] = mapped_column(String(32), nullable=False)
    rate_per_unit: Mapped[Decimal] = mapped_column(Numeric(15, 4), nullable=False)
    total_cost: Mapped[Decimal] = mapped_column(Numeric(15, 4), nullable=False)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Invoice(Base):
    __tablename__ = "billing_invoices"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    invoice_number: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    period_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    subtotal: Mapped[Decimal] = mapped_column(Numeric(15, 4), default=Decimal("0.00"))
    tax_rate: Mapped[Decimal] = mapped_column(Numeric(5, 4), default=Decimal("0.11"))
    tax_amount: Mapped[Decimal] = mapped_column(Numeric(15, 4), default=Decimal("0.00"))
    total: Mapped[Decimal] = mapped_column(Numeric(15, 4), default=Decimal("0.00"))
    currency: Mapped[str] = mapped_column(String(3), default="IDR", server_default="IDR", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="draft")   # -> issued -> paid; void from each of them
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)

    items: Mapped[list["InvoiceItem"]] = relationship("InvoiceItem", back_populates="invoice", cascade="all, delete-orphan", order_by="InvoiceItem.id")


class InvoiceItem(Base):
    __tablename__ = "billing_invoice_items"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    invoice_id: Mapped[int] = mapped_column(Integer, ForeignKey("billing_invoices.id"), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(32), nullable=False)
    resource_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    quantity: Mapped[Decimal] = mapped_column(Numeric(15, 4), nullable=False)
    unit: Mapped[str] = mapped_column(String(32), nullable=False)
    rate_per_unit: Mapped[Decimal] = mapped_column(Numeric(15, 4), nullable=False)
    total: Mapped[Decimal] = mapped_column(Numeric(15, 4), nullable=False)

    invoice: Mapped["Invoice"] = relationship("Invoice", back_populates="items")


class Budget(Base):
    """What a project or a domain wants to spend in a month, without tax."""
    __tablename__ = "billing_budgets"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    project_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)   # or the domain
    domain_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)
    basis: Mapped[str] = mapped_column(String(16), nullable=False)       # actual, forecast
    thresholds: Mapped[list] = mapped_column(JSON, nullable=False)       # percent, ascending
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now)

    notifications: Mapped[list["BudgetNotification"]] = relationship(order_by="BudgetNotification.position", viewonly=True)


class BudgetNotification(Base):
    """Whom the warnings of a budget go to."""
    __tablename__ = "billing_budget_notifications"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    budget_id: Mapped[str] = mapped_column(String(36), ForeignKey("billing_budgets.id", ondelete="CASCADE"), nullable=False, index=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    type: Mapped[str] = mapped_column(String(16), nullable=False)        # webhook, topic
    url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    secret: Mapped[str | None] = mapped_column(String(128), nullable=True)
    topic: Mapped[str | None] = mapped_column(String(64), nullable=True)
    topic_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    topic_project: Mapped[str | None] = mapped_column(String(64), nullable=True)   # a domain has no topics of its own


class BudgetWarning(Base):
    """A threshold that was reached in a month: it does not warn again."""
    __tablename__ = "billing_budget_warnings"
    __table_args__ = (UniqueConstraint("budget_id", "month", "threshold", name="uq_billing_budget_warnings"),)
    id: Mapped[int] = mapped_column(BIG, primary_key=True, autoincrement=True)
    budget_id: Mapped[str] = mapped_column(String(36), ForeignKey("billing_budgets.id", ondelete="CASCADE"), nullable=False)
    month: Mapped[date] = mapped_column(Date, nullable=False)
    threshold: Mapped[int] = mapped_column(Integer, nullable=False)
    cost: Mapped[Decimal] = mapped_column(Numeric(20, 4), nullable=False)   # or the forecast
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class BudgetDelivery(Base):
    """A warning that is to send, or was sent."""
    __tablename__ = "billing_budget_deliveries"
    __table_args__ = (Index("ix_billing_budget_deliveries_due", "status", "next_retry_at"),)
    id: Mapped[int] = mapped_column(BIG, primary_key=True, autoincrement=True)
    notification_id: Mapped[str] = mapped_column(String(36), ForeignKey("billing_budget_notifications.id", ondelete="CASCADE"), nullable=False, index=True)
    budget_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    body: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)      # pending, success, failed
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    response_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    holder: Mapped[str | None] = mapped_column(String(36), nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now)
