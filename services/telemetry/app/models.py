"""The tables of telemetry-api."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, BigInteger, Boolean, DateTime, Float, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

BigId = BigInteger().with_variant(Integer, "sqlite")   # which numbers rows of INTEGER keys only
Values = JSON().with_variant(JSONB(), "postgresql")


def now() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class Sample(Base):
    """Everything that was measured of one resource at one time: {"cpu_percent": 12.5, ...} (names: shared/meters.py)."""
    __tablename__ = "telemetry_samples"
    __table_args__ = (Index("uq_telemetry_samples_resource", "resource_id", "timestamp", unique=True),   # a sample that is sent twice counts once
                      Index("ix_telemetry_samples_project", "project_id", "timestamp"), Index("ix_telemetry_samples_timestamp", "timestamp"))
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    resource_type: Mapped[str] = mapped_column(String(16), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now)
    host: Mapped[str | None] = mapped_column(String(64), nullable=True)
    metrics: Mapped[dict] = mapped_column(Values, nullable=False)


class Hourly(Base):
    """The samples of an hour in short: {"cpu_percent": [average, minimum, maximum, number of samples], ...}."""
    __tablename__ = "telemetry_hourly"
    __table_args__ = (Index("uq_telemetry_hourly_resource", "resource_id", "bucket", unique=True),
                      Index("ix_telemetry_hourly_project", "project_id", "bucket"), Index("ix_telemetry_hourly_bucket", "bucket"))
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    resource_type: Mapped[str] = mapped_column(String(16), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    bucket: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    metrics: Mapped[dict] = mapped_column(Values, nullable=False)


class Progress(Base):
    """Up to when a job of the sweep has come."""
    __tablename__ = "telemetry_progress"
    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


# ── Tables of 1.0 ─────────────────────────────────────────────────────────────
# A telemetry-api of 1.0 that still runs during an upgrade writes them; the sweep moves their rows to telemetry_hourly.

class TelemetryMetric(Base):
    __tablename__ = "telemetry_metrics"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    project_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    metric_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    unit: Mapped[str | None] = mapped_column(String(16), nullable=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True, default=now)
    host: Mapped[str | None] = mapped_column(String(64), nullable=True)


class TelemetryRollup(Base):
    __tablename__ = "telemetry_rollups"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    instance_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    project_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    metric_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    bucket: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    avg_value: Mapped[float] = mapped_column(Float, nullable=False)
    min_value: Mapped[float] = mapped_column(Float, nullable=False)
    max_value: Mapped[float] = mapped_column(Float, nullable=False)
    samples: Mapped[int] = mapped_column(Integer, nullable=False)


class TelemetryMetricType(Base):
    __tablename__ = "telemetry_metric_types"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    unit: Mapped[str | None] = mapped_column(String(16), nullable=True)
    default_enabled: Mapped[bool] = mapped_column(default=True)


# ── Alarms ────────────────────────────────────────────────────────────────────

class TelemetryAlarm(Base):
    """In state `alarm` when `statistic`(metric_type) <comparison> threshold holds in each of the last `evaluation_periods` periods; or, with
    `combine`, when all (and) or one (or) of the alarms in `members` are."""
    __tablename__ = "telemetry_alarms"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    target: Mapped[str] = mapped_column(String(16), nullable=False, default="project", server_default="project")   # project, each, group; see target_of()
    instance_id: Mapped[str | None] = mapped_column(String(64), nullable=True)   # the resource, of whatever type
    group_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    metric_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    comparison: Mapped[str | None] = mapped_column(String(2), nullable=True)
    threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    period: Mapped[int | None] = mapped_column(Integer, nullable=True)
    evaluation_periods: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    statistic: Mapped[str] = mapped_column(String(16), nullable=False, default="avg")
    combine: Mapped[str | None] = mapped_column(String(3), nullable=True)
    members: Mapped[list | None] = mapped_column(JSON, nullable=True)
    breach_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)   # of 1.0
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    state: Mapped[str] = mapped_column(String(24), nullable=False, default="insufficient_data")
    state_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    state_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    resources: Mapped[list | None] = mapped_column(JSON, nullable=True)   # of target `each`: which are in alarm
    evaluated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now)

    actions: Mapped[list[AlarmAction]] = relationship("AlarmAction", order_by="AlarmAction.position", viewonly=True)


class TelemetryAlarmHistory(Base):
    __tablename__ = "telemetry_alarm_history"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    alarm_id: Mapped[str] = mapped_column(String(36), ForeignKey("telemetry_alarms.id", ondelete="CASCADE"), nullable=False, index=True)
    old_state: Mapped[str] = mapped_column(String(24), nullable=False)
    new_state: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now, index=True)


class AlarmAction(Base):
    __tablename__ = "telemetry_alarm_actions"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    alarm_id: Mapped[str] = mapped_column(String(36), ForeignKey("telemetry_alarms.id", ondelete="CASCADE"), nullable=False, index=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    on_state: Mapped[str] = mapped_column(String(24), nullable=False)
    type: Mapped[str] = mapped_column(String(16), nullable=False)   # webhook, topic, scaling_group
    url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    secret: Mapped[str | None] = mapped_column(String(128), nullable=True)
    topic: Mapped[str | None] = mapped_column(String(64), nullable=True)
    topic_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    group_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    change: Mapped[str | None] = mapped_column(String(8), nullable=True)   # add, remove
    amount: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    unit: Mapped[str] = mapped_column(String(8), nullable=False, default="servers", server_default="servers")   # or percent
    repeat: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    last_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AlarmDelivery(Base):
    """An action that is to do, or was done."""
    __tablename__ = "telemetry_alarm_deliveries"
    __table_args__ = (Index("ix_telemetry_alarm_deliveries_due", "status", "next_retry_at"),)
    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    action_id: Mapped[str] = mapped_column(String(36), ForeignKey("telemetry_alarm_actions.id", ondelete="CASCADE"), nullable=False, index=True)
    alarm_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    body: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)   # pending, success, failed, skipped
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    response_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(255), nullable=True)
    holder: Mapped[str | None] = mapped_column(String(36), nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=now, index=True)
