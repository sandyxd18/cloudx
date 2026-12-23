"""Threshold alarms on the metrics of a project."""
from __future__ import annotations

import logging
import operator
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from shared import policy
from shared.auth_middleware import CurrentUser
from shared.domain import owns, visible_projects
from shared.meters import METERS
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .db import DB, SessionLocal, only_one
from .models import Sample, TelemetryAlarm, TelemetryAlarmHistory

log = logging.getLogger("telemetry-alarms")

ALARM_INTERVAL = int(os.getenv("ALARM_INTERVAL", "30"))   # seconds between evaluations
LOCK = 724002

router = APIRouter()

_OPS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le}
_rpc = None


class AlarmIn(BaseModel):
    name: str
    metric_type: str
    instance_id: str | None = None
    comparison: Literal[">", ">=", "<", "<="]
    threshold: float
    period: int = Field(300, ge=30, le=86400)
    evaluation_periods: int = Field(1, ge=1)
    statistic: Literal["avg", "min", "max", "sum", "count"] = "avg"
    enabled: bool = True
    project_id: str | None = None  # admin only


def alarm_dict(a: TelemetryAlarm) -> dict:
    return {c.name: getattr(a, c.name) for c in TelemetryAlarm.__table__.columns}


def _publish(a: TelemetryAlarm, old: str, value: float | None) -> None:
    global _rpc
    try:
        from shared.rpc import RPCClient
        _rpc = _rpc or RPCClient(os.getenv("RABBITMQ_URL"))
        _rpc.publish_event("telemetry.alarm.state_changed", {
            "alarm_id": a.id, "name": a.name, "project_id": a.project_id, "metric_type": a.metric_type,
            "instance_id": a.instance_id, "old_state": old, "state": a.state, "value": value,
            "comparison": a.comparison, "threshold": a.threshold})
    except Exception as exc:  # best-effort: a broker outage must not stop evaluation
        log.warning("alarm event publish failed: %s", exc)


def evaluate_alarms(db: Session, now: datetime | None = None) -> int:
    """Re-evaluate every enabled alarm; publish an event per state change. Returns the number of changes."""
    now = now or datetime.now(timezone.utc)
    changed: list[tuple[TelemetryAlarm, str, float | None]] = []
    _STAT_FUNCS = {
        "avg": func.avg,
        "min": func.min,
        "max": func.max,
        "sum": func.sum,
        "count": func.count,
    }
    for a in db.execute(select(TelemetryAlarm).where(TelemetryAlarm.enabled.is_(True))).scalars().all():
        value = Sample.metrics[a.metric_type].as_float()
        q = select(_STAT_FUNCS.get(a.statistic or "avg", func.avg)(value), func.count(value)).where(
            Sample.project_id == a.project_id, Sample.timestamp >= now - timedelta(seconds=a.period))
        if a.instance_id:
            q = q.where(Sample.resource_id == a.instance_id)
        val, n = db.execute(q).one()
        if not n:
            val = None
            a.breach_count = 0
            new_state = "insufficient_data"
        else:
            val = float(val) if val is not None else 0.0
            if _OPS[a.comparison](val, a.threshold):
                a.breach_count += 1
                if a.breach_count >= (a.evaluation_periods or 1):
                    new_state = "alarm"
                else:
                    new_state = a.state
            else:
                a.breach_count = 0
                new_state = "ok"

        if new_state != a.state:
            old, a.state, a.state_updated_at = a.state, new_state, now
            stat_name = a.statistic or "avg"
            a.state_reason = f"{stat_name}={val:.2f} over {a.period}s" if n else f"no samples in {a.period}s"
            db.add(TelemetryAlarmHistory(alarm_id=a.id, old_state=old, new_state=new_state, reason=a.state_reason, value=val, at=now))
            changed.append((a, old, val))
    db.commit()
    for a, old, val in changed:
        _publish(a, old, val)
    return len(changed)


def _alarm_loop() -> None:
    while True:
        time.sleep(ALARM_INTERVAL)
        try:
            with only_one(LOCK) as mine:
                if mine:
                    with SessionLocal() as db:
                        evaluate_alarms(db)
        except Exception:  # best-effort: keep the loop alive
            log.exception("alarm evaluation failed")


def start() -> None:
    threading.Thread(target=_alarm_loop, daemon=True, name="alarm-loop").start()


def _alarm_or_404(db: Session, alarm_id: str, user: dict) -> TelemetryAlarm:
    a = db.get(TelemetryAlarm, alarm_id)
    if not a or (not owns(user, a.project_id)):
        raise HTTPException(404, "alarm not found")
    return a


@router.post("/telemetry/alarms", status_code=status.HTTP_201_CREATED)
def create_alarm(user: CurrentUser, data: AlarmIn, db: DB):
    if data.metric_type not in METERS:
        raise HTTPException(400, f"unknown metric_type {data.metric_type}")
    project = data.project_id if user.get("role") == "admin" and data.project_id else user.get("project_id")
    if not project:
        raise HTTPException(400, "project_id required")
    a = TelemetryAlarm(**data.model_dump(exclude={"project_id"}), project_id=project)
    db.add(a)
    db.commit()
    return alarm_dict(a)


@router.get("/telemetry/alarms")
def list_alarms(user: CurrentUser, db: DB):
    q = select(TelemetryAlarm).order_by(TelemetryAlarm.created_at)
    if (ids := visible_projects(user)) is not None:
        q = q.where(TelemetryAlarm.project_id.in_(ids))
    return [alarm_dict(a) for a in db.execute(q).scalars()]


@router.get("/telemetry/alarms/{alarm_id}")
def get_alarm(alarm_id: str, user: CurrentUser, db: DB):
    return alarm_dict(_alarm_or_404(db, alarm_id, user))


@router.get("/telemetry/alarms/{alarm_id}/history")
def get_alarm_history(alarm_id: str, user: CurrentUser, db: DB):
    alarm = _alarm_or_404(db, alarm_id, user)
    q = select(TelemetryAlarmHistory).where(TelemetryAlarmHistory.alarm_id == alarm.id).order_by(TelemetryAlarmHistory.at.desc())
    return [
        {
            "id": h.id,
            "alarm_id": h.alarm_id,
            "old_state": h.old_state,
            "new_state": h.new_state,
            "reason": h.reason,
            "value": h.value,
            "at": h.at,
        }
        for h in db.execute(q).scalars().all()
    ]


@router.delete("/telemetry/alarms/{alarm_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_alarm(alarm_id: str, user: CurrentUser, db: DB):
    db.delete(_alarm_or_404(db, alarm_id, user))
    db.commit()


@router.post("/telemetry/alarms/evaluate")
def evaluate_now(user: Annotated[dict, Depends(policy.require("telemetry:alarm:evaluate"))], db: DB):
    return {"changed": evaluate_alarms(db)}
