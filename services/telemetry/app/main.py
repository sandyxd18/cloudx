"""telemetry-api: what the servers, volumes and load balancers of the cloud do, and alarms on it.

The collectors (telemetry-worker, lb-worker, load-balancer-api) send samples; store.py keeps them, and folds them into hours.
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, FiniteFloat, field_validator
from shared import policy
from shared.auth_middleware import AdminOrInternal, require_user_or_internal
from shared.cors import cors_origins
from shared.domain import visible_projects
from shared.meters import METERS
from shared.metrics import check_metrics_token
from shared.request_id_middleware import RequestIDMiddleware
from shared.schema import require_schema
from sqlalchemy import select

from . import actions, alarms, store
from .db import DB, SessionLocal, engine
from .models import Sample
from .store import RAW_HOURS, unit_of

logging.basicConfig(level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
                    format="%(asctime)s [%(name)s] %(levelname)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("telemetry-api")

app = FastAPI(title="CloudX Telemetry API", description="Metrics and alarms of CloudX resources", version="2.0.0")
app.add_middleware(RequestIDMiddleware)
app.add_middleware(CORSMiddleware, allow_origins=cors_origins(), allow_credentials=True, allow_methods=["*"], allow_headers=["*"])
app.include_router(alarms.router)

NAME = r"^[A-Za-z0-9_.-]{1,32}$"
MAX_HOURS = 24 * 366


def _sweep_loop() -> None:
    time.sleep(min(store.SWEEP_INTERVAL, 60))
    while True:
        try:
            store.sweep_once()
            with SessionLocal() as db:
                alarms.forget(db)
                actions.forget(db)
        except Exception:   # a database that is away: try again at the next turn
            log.exception("sweep failed")
        time.sleep(store.SWEEP_INTERVAL)


_stop_actions = None


@app.on_event("startup")
def on_startup():
    global _stop_actions
    require_schema(engine, "telemetry")
    if store.SWEEP_INTERVAL > 0:
        threading.Thread(target=_sweep_loop, daemon=True, name="telemetry-sweeper").start()
    alarms.start()
    _stop_actions = actions.start()
    log.info("Telemetry API started")


@app.on_event("shutdown")
def on_shutdown():
    if _stop_actions:   # lets the requests that are on their way finish
        _stop_actions()


# ── Ingestion ─────────────────────────────────────────────────────────────────

def _now() -> datetime:
    return datetime.now(timezone.utc)


class SampleIn(BaseModel):
    resource_type: Literal["server", "volume", "load_balancer", "database"]
    resource_id: str = Field(min_length=1, max_length=64)
    project_id: str | None = Field(None, max_length=64)
    timestamp: datetime | None = None
    host: str | None = Field(None, max_length=64)
    metrics: dict[str, FiniteFloat] = Field(min_length=1, max_length=64)

    @field_validator("metrics")
    @classmethod
    def names(cls, v: dict) -> dict:
        if bad := [n for n in v if not re.fullmatch(NAME, n)]:
            raise ValueError(f"not the name of a metric: {bad[0][:40]!r}")
        return v


class MetricIn(BaseModel):
    instance_id: str = Field(min_length=1, max_length=64)
    project_id: str | None = Field(None, max_length=64)
    metric_type: str = Field(pattern=NAME)
    value: FiniteFloat
    unit: str | None = None
    timestamp: datetime | None = None
    host: str | None = Field(None, max_length=64)


def _time(t: datetime | None) -> datetime:
    """The time of the measurement; never one that is still to come, from a node whose clock is ahead."""
    return min(store.utc(t), _now()) if t else _now()


@app.post("/telemetry/samples", status_code=status.HTTP_201_CREATED)
def add_samples(user: AdminOrInternal, data: Annotated[list[SampleIn], Field(max_length=5000)], db: DB):
    """What the collectors measured. A sample that is sent again is not stored twice."""
    return {"ingested": store.insert(db, [{**s.model_dump(), "timestamp": _time(s.timestamp)} for s in data])}


def _one_by_one(data: list[MetricIn]) -> list[dict]:
    """Single values, as telemetry-worker of 1.0 sends them, as samples."""
    found: dict[tuple, dict] = {}
    t = _now()
    for m in data:
        at = _time(m.timestamp) if m.timestamp else t
        s = found.setdefault((m.instance_id, at), {"resource_type": "server", "resource_id": m.instance_id, "project_id": m.project_id,
                                                   "timestamp": at, "host": m.host, "metrics": {}})
        s["metrics"][m.metric_type] = m.value
    return list(found.values())


@app.post("/telemetry/metrics", status_code=status.HTTP_201_CREATED)
def create_metric(user: Annotated[dict, Depends(policy.require("telemetry:metric:create"))], data: MetricIn, db: DB):
    row, = _one_by_one([data])
    store.insert(db, [row])
    return {"instance_id": data.instance_id, "project_id": data.project_id, "metric_type": data.metric_type, "value": data.value,
            "unit": unit_of(data.metric_type), "timestamp": row["timestamp"], "host": data.host}


@app.post("/telemetry/metrics/batch", status_code=status.HTTP_201_CREATED)
def create_metrics_batch(user: AdminOrInternal, data: list[MetricIn], db: DB):
    """For a telemetry-worker of 1.0; see POST /telemetry/samples."""
    store.insert(db, _one_by_one(data))
    return {"ingested": len(data)}


# ── Reading ───────────────────────────────────────────────────────────────────

Reader = Annotated[dict, Depends(policy.require("telemetry:metric:list", require_user_or_internal))]


class Which:
    """The resources that a request asks for, of those that the caller may see."""

    def __init__(self, resource_id: str | None = None, instance_id: Annotated[str | None, Query(description="Same as resource_id")] = None,
                 resource_type: Literal["server", "volume", "load_balancer", "database"] | None = None, project_id: str | None = None):
        self.resource_id, self.resource_type, self.project_id = resource_id or instance_id, resource_type, project_id

    def where(self, user: dict) -> list:
        ids, out = visible_projects(user), []   # a domain admin sees the whole domain
        if ids is not None:
            out.append(lambda m: m.project_id.in_(ids))
        for name in ("resource_id", "resource_type", "project_id"):
            if value := getattr(self, name):
                out.append(lambda m, name=name, value=value: getattr(m, name) == value)
        return out


Asked = Annotated[Which, Depends()]
Metric = Annotated[str | None, Query(pattern=NAME)]
Hours = Annotated[int, Query(ge=1, le=MAX_HOURS)]


def _metrics_for(which: Which, metric_type: str | None) -> list[str]:
    return [metric_type] if metric_type else [n for n, m in METERS.items() if which.resource_type in (None, m.resource_type)]


@app.get("/telemetry/metric-types")
def list_metric_types(user: Reader):
    return [{"name": n, **m._asdict()} for n, m in METERS.items()]


@app.get("/telemetry/samples")
def list_samples(user: Reader, db: DB, which: Asked, since: datetime | None = None, until: datetime | None = None,
                 limit: Annotated[int, Query(ge=1, le=1000)] = 100, offset: Annotated[int, Query(ge=0)] = 0):
    """Newest first."""
    q = select(Sample).where(*(w(Sample) for w in which.where(user)))
    if since:
        q = q.where(Sample.timestamp >= since)
    if until:
        q = q.where(Sample.timestamp <= until)
    return [{k: getattr(s, k) for k in ("resource_type", "resource_id", "project_id", "timestamp", "host", "metrics")}
            for s in db.scalars(q.order_by(Sample.timestamp.desc(), Sample.id.desc()).limit(limit).offset(offset))]


@app.get("/telemetry/metrics")
def list_metrics(user: Reader, db: DB, which: Asked, metric_type: Metric = None, since: datetime | None = None, until: datetime | None = None,
                 limit: Annotated[int, Query(ge=1, le=1000)] = 100, offset: Annotated[int, Query(ge=0, le=10000)] = 0):
    """Single values, newest first. GET /telemetry/samples gives them together."""
    q = select(Sample).where(*(w(Sample) for w in which.where(user)))
    if metric_type:
        q = q.where(Sample.metrics[metric_type].as_float().is_not(None))
    if since:
        q = q.where(Sample.timestamp >= since)
    if until:
        q = q.where(Sample.timestamp <= until)
    values = [{"id": s.id, "resource_type": s.resource_type, "resource_id": s.resource_id, "instance_id": s.resource_id, "project_id": s.project_id,
               "metric_type": name, "value": v, "unit": unit_of(name), "timestamp": s.timestamp, "host": s.host}
              for s in db.scalars(q.order_by(Sample.timestamp.desc(), Sample.id.desc()).limit(limit + offset))
              for name, v in s.metrics.items() if metric_type in (None, name)]
    return values[offset:offset + limit]


@app.get("/telemetry/stats")
def get_stats(user: Reader, db: DB, which: Asked, metric_type: Metric = None, hours: Hours = 1):
    """Average, minimum, maximum and the newest value of each metric of each resource."""
    where, now = which.where(user), _now()
    since = now - timedelta(hours=hours)
    newest = {s.resource_id: s for s in store.latest(db, where, max(since, now - timedelta(hours=RAW_HOURS)))}
    types = {n: m.resource_type for n, m in METERS.items()}
    out = []
    for (rid, name), (avg, low, high, n) in store.by_resource(db, where, _metrics_for(which, metric_type), since, now, hours > RAW_HOURS).items():
        s = newest.get(rid)
        out.append({"metric_type": name, "resource_type": s.resource_type if s else types.get(name), "resource_id": rid, "instance_id": rid, "unit": unit_of(name),
                    "count": n, "avg": avg, "min": low, "max": high, "last": s.metrics.get(name) if s else None, "last_ts": s.timestamp if s else None})
    return sorted(out, key=lambda r: (r["metric_type"], r["resource_id"]))


STEPS = {"minute": 60, "hour": 3600, "day": 86400}


@app.get("/telemetry/series")
def get_series(user: Reader, db: DB, which: Asked, metric_type: Annotated[str, Query(pattern=NAME)], hours: Hours = 1,
               granularity: Literal["auto", "raw", "minute", "hour", "day"] = "auto"):
    """One metric over time. Without a resource: over all resources that the caller may see. `auto` gives at most some 750 points."""
    where, now = which.where(user), _now()
    since = now - timedelta(hours=hours)
    if granularity == "raw":
        if not which.resource_id:
            raise HTTPException(400, "raw needs a resource_id")
        v = Sample.metrics[metric_type].as_float()
        rows = db.execute(select(Sample.timestamp, v).where(Sample.timestamp >= since, v.is_not(None), *(w(Sample) for w in where)).order_by(Sample.timestamp))
        return [{"timestamp": t, "avg": x, "min": x, "max": x, "count": 1} for t, x in rows]
    step = STEPS.get(granularity) or next(s for limit, s in ((3, 60), (RAW_HOURS, 300), (720, 3600), (MAX_HOURS, 86400)) if hours <= limit)
    return [{"timestamp": t, "avg": a, "min": low, "max": high, "count": n}
            for t, (a, low, high, n) in store.series(db, where, metric_type, since, now, step).items()]


@app.get("/telemetry/instances/{instance_id}/stats")
def get_instance_stats(user: Reader, db: DB, instance_id: str, hours: Hours = 24):
    now = _now()
    found = store.by_resource(db, Which(resource_id=instance_id).where(user), METERS, now - timedelta(hours=hours), now, hours > RAW_HOURS)
    if not found:
        raise HTTPException(status_code=404, detail="no metrics for instance")
    return {"instance_id": instance_id, "metrics": {name: {"avg": a, "min": low, "max": high, "count": n} for (_, name), (a, low, high, n) in found.items()}}


@app.get("/telemetry/rollups")
def list_rollups(user: Reader, db: DB, which: Asked, metric_type: Annotated[str, Query(pattern=NAME)], days: Annotated[int, Query(ge=1, le=3650)] = 30,
                 granularity: Literal["hour", "day"] = "hour"):
    now = _now()
    found = store.series(db, which.where(user), metric_type, now - timedelta(days=days), now, STEPS[granularity])
    return [{"bucket": t, "avg": a, "min": low, "max": high, "samples": n} for t, (a, low, high, n) in found.items()]


@app.get("/metrics", response_class=PlainTextResponse)
def prometheus_metrics(request: Request, db: DB):
    """The newest value of each metric of each resource, for Prometheus."""
    check_metrics_token(request)

    def label(name: str, value) -> str:
        value = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        return f'{name}="{value}"'
    lines = ["# TYPE cloudx_metric gauge"]
    for s in store.latest(db, [], _now() - timedelta(minutes=5)):
        labels = ",".join(label(k, v) for k, v in (("instance_id", s.resource_id), ("resource_type", s.resource_type), ("project_id", s.project_id)) if v)
        lines += [f"cloudx_metric{{{labels},{label('metric_type', name)}}} {v} {int(store.utc(s.timestamp).timestamp() * 1000)}" for name, v in s.metrics.items()]
    return "\n".join(lines) + "\n"


@app.delete("/telemetry/metrics/cleanup", status_code=status.HTTP_204_NO_CONTENT)
def cleanup_old_metrics(user: AdminOrInternal):
    """Fold and clean now. telemetry-api does it by itself every 10 minutes."""
    store.sweep_once()


try:
    from shared.metrics import setup_metrics
    setup_metrics(app, "telemetry-api")
except Exception:  # best-effort: /metrics is optional, the API must still start
    pass

@app.get("/health")
def health_check():
    return {"status": "ok", "service": "telemetry-api"}
