"""Alarms on the metrics of a project."""
from __future__ import annotations

import logging
import operator
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, FiniteFloat, ValidationError, field_validator, model_validator
from shared import policy
from shared.domain import owns, visible_projects
from shared.meters import METERS
from sqlalchemy import Integer, cast, delete, func, select, text
from sqlalchemy.orm import Session

from . import actions, targets
from .actions import ActionIn
from .db import DB, SessionLocal, only_one
from .models import AlarmDelivery, Sample, TelemetryAlarm, TelemetryAlarmHistory

log = logging.getLogger("telemetry-alarms")

ALARM_INTERVAL = int(os.getenv("ALARM_INTERVAL", "30"))   # seconds between evaluations
MAX_ALARMS = 100                   # of one project
MAX_WINDOW = 86400                 # seconds that all periods of an alarm take
KEEP_HISTORY = timedelta(days=30)
LOCK, LOCK_PROJECT = 724002, 724016

router = APIRouter()

_OPS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le}
_STATISTICS = {"avg": func.avg, "min": func.min, "max": func.max, "sum": func.sum, "count": func.count}
_RULE = ("metric_type", "target", "instance_id", "group_id", "comparison", "threshold", "period", "evaluation_periods", "statistic", "combine", "members")
_rpc = None


# ── What an alarm is ──────────────────────────────────────────────────────────

class AlarmIn(BaseModel):
    """A limit for a metric, or a combination of other alarms (`combine` and `alarms`)."""
    name: str = Field(min_length=1, max_length=128)
    metric_type: str | None = None
    target: Literal["project", "each", "resource", "group"] | None = Field(None, description=(
        "What is compared: the average over the project (default), each server, volume or load balancer by itself, one of them (resource_id), "
        "or the average over the servers of a scaling group (group_id)"))
    resource_id: str | None = Field(None, min_length=1, max_length=64)
    instance_id: str | None = Field(None, min_length=1, max_length=64, description="Same as resource_id")
    group_id: str | None = Field(None, pattern=actions.REF)
    comparison: Literal[">", ">=", "<", "<="] | None = None
    threshold: FiniteFloat | None = None
    period: int = Field(300, ge=60, le=MAX_WINDOW)
    evaluation_periods: int = Field(1, ge=1, description="So many periods in a row")
    statistic: Literal["avg", "min", "max", "sum", "count"] = "avg"
    combine: Literal["and", "or"] | None = None
    alarms: list[str] | None = Field(None, min_length=2, max_length=10)
    enabled: bool = True
    actions: list[ActionIn] = Field([], max_length=actions.MAX_ACTIONS)
    project_id: str | None = None   # another project that the caller sees

    @field_validator("name")
    @classmethod
    def no_nul(cls, v: str) -> str:
        if "\x00" in v or not v.strip():
            raise ValueError("not a name")
        return v

    @model_validator(mode="after")
    def complete(self):
        self.instance_id = self.resource_id = self.resource_id or self.instance_id
        if self.combine or self.alarms:
            if not (self.combine and self.alarms) or self.metric_type or self.target or self.instance_id or self.group_id or self.comparison or self.threshold is not None:
                raise ValueError("a combined alarm has combine and alarms, and no metric of its own")
            if len(set(self.alarms)) < len(self.alarms):
                raise ValueError("alarms: one is there twice")
            return self
        if not self.metric_type or not self.comparison or self.threshold is None:
            raise ValueError("an alarm needs metric_type, comparison and threshold, or combine and alarms")
        self.target = self.target or ("resource" if self.instance_id else "group" if self.group_id else "project")
        if (self.target == "resource") != bool(self.instance_id) or (self.target == "group") != bool(self.group_id):
            raise ValueError("resource_id goes with the target resource, and group_id with the target group")
        if self.target == "group" and self.metric_type in METERS and METERS[self.metric_type].resource_type != "server":
            raise ValueError("the target group needs a metric of servers")
        if self.period * self.evaluation_periods > MAX_WINDOW:
            raise ValueError("all periods together are longer than a day")
        return self

    def columns(self) -> dict:
        c = self.model_dump(exclude={"project_id", "actions", "alarms", "resource_id"}) | {"members": self.alarms, "target": self.target or "project"}
        return c | {"period": None, "evaluation_periods": 1, "statistic": "avg"} if self.combine else c


def target_of(a: TelemetryAlarm) -> str | None:
    """A telemetry-api of 1.0 writes no target."""
    return None if a.combine else "resource" if a.instance_id else a.target


def alarm_dict(a: TelemetryAlarm, shown: list[dict] | None = None) -> dict:
    d = {c.name: getattr(a, c.name) for c in TelemetryAlarm.__table__.columns if c.name not in ("breach_count", "members")}
    return d | {"target": target_of(a), "resource_id": a.instance_id, "alarms": a.members, "resources": a.resources or [],
                "actions": [actions.view(x) for x in a.actions] if shown is None else shown}


# ── Evaluation ────────────────────────────────────────────────────────────────

def _send_event(message: dict) -> None:
    global _rpc
    try:
        from shared.rpc import RPCClient
        _rpc = _rpc or RPCClient(os.getenv("RABBITMQ_URL"))
        _rpc.publish_event("telemetry.alarm.state_changed", message)
    except Exception as exc:  # best-effort: a broker outage must not stop evaluation
        log.warning("alarm event publish failed: %s", exc)


def _message(a: TelemetryAlarm, old: str, now: datetime) -> dict:
    return {"alarm_id": a.id, "name": a.name, "project_id": a.project_id, "old_state": old, "state": a.state, "reason": a.state_reason, "value": a.value,
            "resources": (a.resources or [])[:20], "metric_type": a.metric_type, "target": target_of(a), "instance_id": a.instance_id, "group_id": a.group_id,
            "comparison": a.comparison, "threshold": a.threshold, "at": now.isoformat()}


def _values(db: Session, a: TelemetryAlarm, now: datetime, servers: list[str] | None) -> dict[str | None, list[float | None]]:
    """The statistic of each period, the one that ends now first: {resource id: values}; of everything together: {None: values}."""
    v, t = Sample.metrics[a.metric_type].as_float(), Sample.timestamp
    if db.get_bind().dialect.name == "postgresql":
        back = cast(func.floor((now.timestamp() - func.extract("epoch", t)) / a.period), Integer)
    else:
        back = (int(now.timestamp()) - cast(func.strftime("%s", t), Integer)).self_group().op("/")(a.period)
    back = back.label("back")
    who = [Sample.resource_id] if target_of(a) == "each" else []
    q = select(back, func.count(v), _STATISTICS[a.statistic](v), *who).where(
        Sample.project_id == a.project_id, t > now - timedelta(seconds=a.period * a.evaluation_periods), t <= now).group_by(back, *who)
    if a.instance_id:
        q = q.where(Sample.resource_id == a.instance_id)
    if servers is not None:
        q = q.where(Sample.resource_id.in_(servers))
    found: dict[str | None, list[float | None]] = {}
    for i, n, value, *rid in db.execute(q):
        if n and i < a.evaluation_periods:
            found.setdefault(rid[0] if rid else None, [None] * a.evaluation_periods)[max(i, 0)] = float(value)
    return found


def _state(values: list[float | None], breaches, was_alarm: bool) -> str | None:
    """None: too little is known to change anything."""
    if values[0] is None:
        return "insufficient_data"
    if not breaches(values[0]):
        return "ok"
    if was_alarm or all(v is not None and breaches(v) for v in values):
        return "alarm"
    return None if None in values else "ok"


def _judge(db: Session, a: TelemetryAlarm, now: datetime, servers: list[str] | None = None) -> tuple[str | None, float | None, str, list[str]]:
    """(state, value, reason, resources in alarm)"""
    if a.combine:
        names = dict(db.execute(select(TelemetryAlarm.id, TelemetryAlarm.name).where(TelemetryAlarm.id.in_(a.members))).all())
        states = dict(db.execute(select(TelemetryAlarm.id, TelemetryAlarm.state).where(TelemetryAlarm.id.in_(a.members), TelemetryAlarm.enabled.is_(True))).all())
        got = [states.get(m, "insufficient_data") for m in a.members]
        decides, other = ("ok", "alarm") if a.combine == "and" else ("alarm", "ok")
        state = decides if decides in got else other if set(got) == {other} else "insufficient_data"
        return state, None, ", ".join(f"{names.get(m, m)}: {s}" for m, s in zip(a.members, got)), []
    breaches = lambda v: _OPS[a.comparison](v, a.threshold)   # noqa: E731
    found, before, each = _values(db, a, now, servers), set(a.resources or []), target_of(a) == "each"
    current = {rid: v for rid, v in found.items() if v[0] is not None}
    if not current:
        return "insufficient_data", None, f"no samples in the last {a.period} s", []
    states = {rid: _state(v, breaches, rid in before if each else a.state == "alarm") for rid, v in current.items()}
    order = sorted(current, key=lambda rid: current[rid][0], reverse=a.comparison[0] == ">")   # the worst first
    value, firing = current[order[0]][0], [rid for rid in order if states[rid] == "alarm"]
    state = "alarm" if firing else "ok" if "ok" in states.values() else None
    said = f"{a.statistic} over {a.period} s" + (f", {a.evaluation_periods} times in a row" if state == "alarm" and a.evaluation_periods > 1 else "")
    if not each:
        return state, value, f"{value:.6g} ({said})", []
    listed = ", ".join(f"{rid} {current[rid][0]:.6g}" for rid in (firing or order)[:3])
    return state, value, f"{len(firing)} of {len(current)}: {listed} ({said})", firing


def _enter(db: Session, a: TelemetryAlarm, state: str, now: datetime) -> str:
    """Change the state, with its history; the old one is the answer."""
    old, a.state, a.state_updated_at = a.state, state, now
    db.add(TelemetryAlarmHistory(alarm_id=a.id, old_state=old, new_state=state, reason=a.state_reason, value=a.value, at=now))
    return old


def _evaluate(db: Session, alarm_id: str, now: datetime, servers: list[str] | None, gone: bool) -> dict | None:
    """Evaluate one alarm; the message about its new state, if it has one."""
    a = db.scalar(select(TelemetryAlarm).where(TelemetryAlarm.id == alarm_id, TelemetryAlarm.enabled.is_(True)).with_for_update().execution_options(populate_existing=True))
    if not a:
        return None
    if gone:
        state, value, reason, resources = "insufficient_data", None, "the scaling group no longer exists", []
    else:
        state, value, reason, resources = _judge(db, a, now, servers)
    a.value, a.state_reason, a.resources, a.evaluated_at = value, reason[:255], resources, now
    message, again = None, state in (None, a.state)
    if not again:
        message = _message(a, _enter(db, a, state, now), now)
    todo = actions.enqueue(db, a, message or _message(a, a.state, now), now, again)
    db.commit()
    if todo:
        actions.WAKE.set()
    return message


def evaluate_alarms(db: Session, now: datetime | None = None) -> int:
    """Evaluate the alarms that are due, those that others are combined of first. Returns how many changed their state."""
    now, changed = now or datetime.now(timezone.utc), 0
    A = TelemetryAlarm
    groups: dict[tuple[str, str], list[str] | None] = {}
    todo = db.execute(select(A.id, A.project_id, A.period, A.evaluated_at, A.instance_id, A.target, A.group_id).where(A.enabled.is_(True)).order_by(A.combine.is_not(None), A.created_at)).all()
    db.commit()
    for alarm_id, project, period, at, instance, target, group in todo:
        every = min(max((period or 0) / 10, ALARM_INTERVAL), 300)   # a long period changes slowly, and takes longer to read
        if at and (now - (at if at.tzinfo else at.replace(tzinfo=timezone.utc))).total_seconds() < every - 1:
            continue
        servers, gone = None, False
        try:
            if target == "group" and group and not instance:
                if (project, group) not in groups:
                    groups[project, group] = targets.group_servers(project, group)
                servers = groups[project, group]
                gone = servers is None
            if message := _evaluate(db, alarm_id, now, servers, gone):
                changed += 1
                _send_event(message)
        except targets.Unavailable as exc:   # nothing is known, so nothing changes
            log.warning("alarm %s: the servers of scaling group %s are not known: %s", alarm_id, group, exc)
        except Exception:
            db.rollback()
            log.exception("alarm %s could not be evaluated", alarm_id)
    return changed


def forget(db: Session, now: datetime | None = None) -> None:
    db.execute(delete(TelemetryAlarmHistory).where(TelemetryAlarmHistory.at < (now or datetime.now(timezone.utc)) - KEEP_HISTORY))
    db.commit()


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


# ── Routes ────────────────────────────────────────────────────────────────────

def _gate(action: str):
    return Annotated[dict, Depends(policy.require(f"telemetry:alarm:{action}"))]


def _alarm_or_404(db: Session, alarm_id: str, user: dict, lock: bool = False) -> TelemetryAlarm:
    q = select(TelemetryAlarm).where(TelemetryAlarm.id == alarm_id)
    a = db.scalar(q.with_for_update().execution_options(populate_existing=True) if lock else q)
    if not a or (not owns(user, a.project_id)):
        raise HTTPException(404, "alarm not found")
    return a


def _lock_project(db: Session, project: str) -> None:
    """Until the end of the transaction nobody else makes, changes or deletes an alarm of the project."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:k, hashtext(:p))"), {"k": LOCK_PROJECT, "p": project})


def _check(project: str, data: AlarmIn) -> None:
    """What only this service and orchestration know. Without a lock."""
    if data.metric_type and data.metric_type not in METERS:
        raise HTTPException(400, f"unknown metric_type {data.metric_type}")
    if data.group_id:
        try:
            if not (group := targets.group(project, data.group_id)):
                raise HTTPException(404, f"The project has no scaling group {data.group_id}")
            data.group_id = group["id"]   # a name can change
        except targets.Unavailable:
            raise HTTPException(503, "orchestration does not answer") from None


def _check_members(db: Session, project: str, members: list[str] | None) -> None:
    if not members:
        return
    found = dict(db.execute(select(TelemetryAlarm.id, TelemetryAlarm.combine).where(TelemetryAlarm.id.in_(members), TelemetryAlarm.project_id == project)).all())
    for m in members:
        if m not in found:
            raise HTTPException(404, f"The project has no alarm {m}")
        if found[m]:
            raise HTTPException(422, f"{m} is a combined alarm itself")


@router.post("/telemetry/alarms", status_code=status.HTTP_201_CREATED)
def create_alarm(user: _gate("create"), data: AlarmIn, db: DB):
    """The answer is the only one that has the secrets of webhooks."""
    project = data.project_id or user.get("project_id")
    if not project:
        raise HTTPException(400, "project_id required")
    if not owns(user, project):
        raise HTTPException(403, "not a project of yours")
    _check(project, data)
    todo = actions.prepare(project, data.actions, {})
    _lock_project(db, project)
    if db.scalar(select(func.count()).select_from(TelemetryAlarm).where(TelemetryAlarm.project_id == project)) >= MAX_ALARMS:
        raise HTTPException(413, f"A project can have {MAX_ALARMS} alarms")
    _check_members(db, project, data.alarms)
    a = TelemetryAlarm(**data.columns(), project_id=project)
    db.add(a)
    db.flush()
    shown = actions.replace(db, a, todo)
    db.commit()
    return alarm_dict(a, shown)


@router.get("/telemetry/alarms")
def list_alarms(user: _gate("list"), db: DB):
    q = select(TelemetryAlarm).order_by(TelemetryAlarm.created_at)
    if (ids := visible_projects(user)) is not None:
        q = q.where(TelemetryAlarm.project_id.in_(ids))
    return [alarm_dict(a) for a in db.scalars(q)]


@router.get("/telemetry/alarms/{alarm_id}")
def get_alarm(alarm_id: str, user: _gate("show"), db: DB):
    return alarm_dict(_alarm_or_404(db, alarm_id, user))


def _merged(a: TelemetryAlarm, given: dict) -> AlarmIn:
    """The alarm as it would be after the change."""
    if not given or "project_id" in given:
        raise HTTPException(422, "Nothing to change")
    now = {k: getattr(a, k) for k in ("name", "enabled")}
    if a.combine:
        now |= {"combine": a.combine, "alarms": a.members}
    else:
        now |= {k: getattr(a, k) for k in ("metric_type", "comparison", "threshold", "period", "evaluation_periods", "statistic")}
        if not {"target", "resource_id", "instance_id", "group_id"} & set(given):
            now |= {"target": target_of(a), "instance_id": a.instance_id, "group_id": a.group_id}
    try:
        return AlarmIn(**{**now, **given})
    except ValidationError as exc:
        raise HTTPException(422, "; ".join(e["msg"].removeprefix("Value error, ") if not e["loc"] else f"{'.'.join(map(str, e['loc']))}: {e['msg']}"
                                           for e in exc.errors())) from None


@router.patch("/telemetry/alarms/{alarm_id}")
def update_alarm(alarm_id: str, given: dict, user: _gate("update"), db: DB):
    """Only what is given changes; `actions` replaces all of them. With another rule, or after it was off, the alarm starts anew."""
    a = _alarm_or_404(db, alarm_id, user)
    project = a.project_id
    todo = None
    data = _merged(a, given)
    if data.metric_type != a.metric_type or data.group_id != a.group_id:
        _check(project, data)
        if "group_id" in given:
            given["group_id"] = data.group_id
    if "actions" in given:
        todo = actions.prepare(project, data.actions, {x.id: x for x in a.actions})
    db.rollback()   # the checks took a while: from here on with a lock
    _lock_project(db, project)
    a = _alarm_or_404(db, alarm_id, user, lock=True)
    columns = _merged(a, given).columns()
    _check_members(db, project, columns["members"])
    before = {k: getattr(a, k) for k in _RULE} | {"target": target_of(a) or "project"}
    anew = "the alarm was changed" if any(columns[k] != before[k] for k in _RULE) else "the alarm was turned off" if a.enabled and not columns["enabled"] else None
    for k, v in columns.items():
        setattr(a, k, v)
    if anew:
        a.state_reason, a.value, a.resources, a.evaluated_at = anew, None, [], None
        if a.state != "insufficient_data":
            _enter(db, a, "insufficient_data", datetime.now(timezone.utc))
    shown = actions.replace(db, a, todo) if todo is not None else None
    db.commit()
    return alarm_dict(a, shown)


@router.get("/telemetry/alarms/{alarm_id}/history")
def get_alarm_history(alarm_id: str, user: _gate("show"), db: DB, limit: Annotated[int, Query(ge=1, le=1000)] = 100):
    """The newest first; 30 days."""
    H = TelemetryAlarmHistory
    q = select(H).where(H.alarm_id == _alarm_or_404(db, alarm_id, user).id).order_by(H.at.desc(), H.id.desc()).limit(limit)
    return [{k: getattr(h, k) for k in ("id", "alarm_id", "old_state", "new_state", "reason", "value", "at")} for h in db.scalars(q)]


@router.get("/telemetry/alarms/{alarm_id}/deliveries")
def get_alarm_deliveries(alarm_id: str, user: _gate("show"), db: DB, limit: Annotated[int, Query(ge=1, le=1000)] = 100):
    """What the actions did, the newest first; 7 days."""
    a, D = _alarm_or_404(db, alarm_id, user), AlarmDelivery
    types = {x.id: x.type for x in a.actions}
    return [{"id": d.id, "action_id": d.action_id, "type": types.get(d.action_id), "state": d.body.get("state"), "status": d.status, "attempts": d.attempts,
             "response_code": d.response_code, "error": d.last_error, "next_retry_at": d.next_retry_at, "created_at": d.created_at}
            for d in db.scalars(select(D).where(D.alarm_id == a.id).order_by(D.id.desc()).limit(limit))]


@router.delete("/telemetry/alarms/{alarm_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_alarm(alarm_id: str, user: _gate("delete"), db: DB):
    project = _alarm_or_404(db, alarm_id, user).project_id
    _lock_project(db, project)
    a = _alarm_or_404(db, alarm_id, user, lock=True)
    users = [name for name, members in db.execute(select(TelemetryAlarm.name, TelemetryAlarm.members).where(
        TelemetryAlarm.project_id == project, TelemetryAlarm.combine.is_not(None))) if alarm_id in members]
    if users:
        raise HTTPException(409, f"Combined alarms use it: {', '.join(users[:5])}")
    actions.remove(db, actions.AlarmAction.alarm_id == a.id)
    db.execute(delete(TelemetryAlarmHistory).where(TelemetryAlarmHistory.alarm_id == a.id))
    db.execute(delete(TelemetryAlarm).where(TelemetryAlarm.id == a.id))
    db.commit()


@router.post("/telemetry/alarms/evaluate")
def evaluate_now(user: _gate("evaluate"), db: DB):
    with only_one(LOCK) as mine:
        if not mine:
            raise HTTPException(409, "The alarms are being evaluated now")
        return {"changed": evaluate_alarms(db)}
