"""Samples: storing, reading, and folding them into hours."""
import logging
import os
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

from shared.meters import METERS
from sqlalchemy import BigInteger, Integer, cast, delete, func, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from .db import SessionLocal, only_one
from .models import Hourly, Progress, Sample, TelemetryMetric, TelemetryRollup

log = logging.getLogger("telemetry-store")

METRICS_RETENTION_DAYS = int(os.getenv("METRICS_RETENTION_DAYS", "7"))      # samples
ROLLUP_RETENTION_DAYS = int(os.getenv("ROLLUP_RETENTION_DAYS", "365"))       # hours
SWEEP_INTERVAL = float(os.getenv("TELEMETRY_SWEEP_INTERVAL", "600"))
LATE = timedelta(minutes=15)       # an hour is folded this long after its end; collectors keep samples for 10 minutes at most
RAW_HOURS = 24                     # longer ranges are read from the hours
BATCH = 5000
LOCK = 724001
HOUR = timedelta(hours=1)

Stats = list   # [average, minimum, maximum, number of samples]


def utc(t: datetime) -> datetime:
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)   # sqlite gives no zone


def hour_of(t: datetime) -> datetime:
    return utc(t).replace(minute=0, second=0, microsecond=0)


def unit_of(metric: str) -> str | None:
    return METERS[metric].unit if metric in METERS else None


# ── Writing ───────────────────────────────────────────────────────────────────

def insert(db: Session, rows: list[dict]) -> int:
    """Store samples; one of the same resource and time that is there already stays."""
    if not rows:
        return 0
    dialect = postgresql if db.get_bind().dialect.name == "postgresql" else sqlite
    done = 0
    for i in range(0, len(rows), 500):
        done += len(db.execute(dialect.insert(Sample.__table__).values(rows[i:i + 500]).on_conflict_do_nothing(
            index_elements=["resource_id", "timestamp"]).returning(Sample.__table__.c.id)).all())
    db.commit()
    return done


def merged(a: Stats | None, b: Stats) -> Stats:
    if not a or not a[3]:
        return b
    n = a[3] + b[3]
    return [(a[0] * a[3] + b[0] * b[3]) / n, min(a[1], b[1]), max(a[2], b[2]), n] if n else a


# ── Reading ───────────────────────────────────────────────────────────────────

class Source:
    """The same question to samples and to hours: average, minimum, maximum and number of a metric."""

    def __init__(self, model):
        self.model = model
        self.time = model.timestamp if model is Sample else model.bucket

    def stats(self, metric: str) -> list:
        if self.model is Sample:
            v = Sample.metrics[metric].as_float()
            return [func.avg(v), func.min(v), func.max(v), func.count(v)]
        avg, low, high, n = (Hourly.metrics[(metric, i)].as_float() for i in range(4))
        return [func.sum(avg * n) / func.nullif(func.sum(n), 0), func.min(low), func.max(high), func.sum(n)]


def sources(db: Session, since: datetime, until: datetime, hourly: bool) -> list[tuple[Source, datetime, datetime]]:
    """Where to read a range: samples, or hours and the samples that are not folded yet."""
    if not hourly:
        return [(Source(Sample), since, until)]
    p = db.get(Progress, "hourly")
    folded = utc(p.at) if p else since
    return [(Source(Hourly), hour_of(since), folded), (Source(Sample), max(since, folded), until)]


def _bucket(db: Session, column, step: int):
    if db.get_bind().dialect.name == "postgresql":
        seconds = func.extract("epoch", column)
        return cast(func.floor(seconds / step) * step, BigInteger)
    return cast(func.strftime("%s", column), Integer).op("/")(step).op("*")(step)   # whole numbers: sqlite drops the rest


def by_resource(db: Session, where: list, metrics: Iterable[str], since: datetime, until: datetime, hourly: bool) -> dict[tuple[str, str], Stats]:
    """{(resource id, metric): stats}. `where` gives the conditions for a model."""
    metrics, out = list(metrics), {}
    for src, a, b in sources(db, since, until, hourly):
        m = src.model
        columns = [c for name in metrics for c in src.stats(name)]
        for row in db.execute(select(m.resource_id, *columns).where(src.time >= a, src.time < b, *(w(m) for w in where)).group_by(m.resource_id)):
            for i, name in enumerate(metrics):
                got = row[1 + 4 * i:5 + 4 * i]
                if got[3]:
                    key = (row[0], name)
                    out[key] = merged(out.get(key), [float(got[0]), float(got[1]), float(got[2]), int(got[3])])
    return out


def series(db: Session, where: list, metric: str, since: datetime, until: datetime, step: int) -> dict[datetime, Stats]:
    """{start of the interval: stats}, over all resources that match."""
    out: dict[datetime, Stats] = {}
    for src, a, b in sources(db, since, until, step >= 3600 and until - since > timedelta(hours=RAW_HOURS)):
        m = src.model
        t = _bucket(db, src.time, step).label("t")
        for start, avg, low, high, n in db.execute(select(t, *src.stats(metric)).where(src.time >= a, src.time < b, *(w(m) for w in where)).group_by(t)):
            if n:
                key = datetime.fromtimestamp(int(start), timezone.utc)
                out[key] = merged(out.get(key), [float(avg), float(low), float(high), int(n)])
    return dict(sorted(out.items()))


def latest(db: Session, where: list, since: datetime) -> list[Sample]:
    """The newest sample of each resource."""
    newest = (select(Sample.resource_id, func.max(Sample.timestamp).label("t")).where(Sample.timestamp >= since, *(w(Sample) for w in where))
              .group_by(Sample.resource_id).subquery())
    return list(db.scalars(select(Sample).join(newest, (Sample.resource_id == newest.c.resource_id) & (Sample.timestamp == newest.c.t))))


# ── Folding into hours ────────────────────────────────────────────────────────

def _merge_hours(db: Session, hours: dict[tuple[str, datetime], dict]) -> None:
    """{(resource id, hour): {"resource_type", "project_id", "metrics": {name: stats}}} is added to what the hours hold already."""
    keys = list(hours)
    for i in range(0, len(keys), 500):
        part = keys[i:i + 500]
        there = {(h.resource_id, utc(h.bucket)): h for h in db.scalars(select(Hourly).where(
            Hourly.resource_id.in_({k[0] for k in part}), Hourly.bucket.in_({k[1] for k in part})))}
        for key in part:
            new, h = hours[key], there.get(key)
            if h is None:
                db.add(Hourly(resource_id=key[0], bucket=key[1], **new))
            else:
                h.project_id = h.project_id or new["project_id"]
                h.metrics = {**h.metrics, **{name: merged(h.metrics.get(name), s) for name, s in new["metrics"].items()}}
        db.flush()


def _new_hour(resource_type: str, project_id: str | None) -> dict:
    return {"resource_type": resource_type, "project_id": project_id, "metrics": {}}


def fold(db: Session, now: datetime) -> None:
    """Fold the samples of every hour that is over; each hour in a transaction of its own, and once."""
    p, end = db.get(Progress, "hourly"), hour_of(now - LATE)
    while True:
        q = select(func.min(Sample.timestamp)).where(Sample.timestamp < end)
        first = db.scalar(q.where(Sample.timestamp >= p.at) if p else q)
        if first is None:
            break
        start, hours, sums = hour_of(first), {}, defaultdict(lambda: [0.0, None, None, 0])
        for rtype, rid, project, metrics in db.execute(select(Sample.resource_type, Sample.resource_id, Sample.project_id, Sample.metrics).where(
                Sample.timestamp >= start, Sample.timestamp < start + HOUR).execution_options(yield_per=BATCH)):
            h = hours.setdefault((rid, start), _new_hour(rtype, project))
            h["project_id"] = project or h["project_id"]
            for name, v in metrics.items():
                s = sums[rid, name]
                s[0], s[1], s[2], s[3] = s[0] + v, v if s[1] is None else min(s[1], v), v if s[2] is None else max(s[2], v), s[3] + 1
        for (rid, name), (total, low, high, n) in sums.items():
            hours[rid, start]["metrics"][name] = [total / n, low, high, n]
        _merge_hours(db, hours)
        p = db.merge(Progress(name="hourly", at=start + HOUR))
        db.commit()
    if p is None or utc(p.at) < end:   # nothing was measured since; what is read as an hour starts here
        db.merge(Progress(name="hourly", at=end))
        db.commit()


def fold_1_0(db: Session, now: datetime) -> None:
    """Move the rows of the tables of 1.0 to the hours, one hour or BATCH rows at a time."""
    M, R, end = TelemetryMetric, TelemetryRollup, hour_of(now - LATE)
    while (first := db.scalar(select(func.min(M.timestamp)).where(M.timestamp < end))) is not None:
        start, hours = hour_of(first), {}
        this = (M.timestamp >= start, M.timestamp < start + HOUR)
        for rid, name, project, *stats in db.execute(select(M.instance_id, M.metric_type, func.max(M.project_id), func.avg(M.value), func.min(M.value),
                                                            func.max(M.value), func.count()).where(*this).group_by(M.instance_id, M.metric_type)):
            hours.setdefault((rid, start), _new_hour("server", project))["metrics"][name] = stats
        _merge_hours(db, hours)
        db.execute(delete(M).where(*this).execution_options(synchronize_session=False))
        db.commit()
    while rows := db.scalars(select(R).order_by(R.instance_id, R.bucket).limit(BATCH)).all():
        hours = {}
        for r in rows:
            h = hours.setdefault((r.instance_id, hour_of(r.bucket)), _new_hour("server", r.project_id))["metrics"]
            h[r.metric_type] = merged(h.get(r.metric_type), [r.avg_value, r.min_value, r.max_value, r.samples])
        _merge_hours(db, hours)
        db.execute(delete(R).where(R.id.in_([r.id for r in rows])).execution_options(synchronize_session=False))
        db.commit()
        db.expunge_all()


def prune(db: Session, now: datetime) -> None:
    p = db.get(Progress, "hourly")
    if not p:
        return
    for model, column, limit in ((Sample, Sample.timestamp, min(now - timedelta(days=METRICS_RETENTION_DAYS), utc(p.at))),
                                 (Hourly, Hourly.bucket, now - timedelta(days=ROLLUP_RETENTION_DAYS))):
        while ids := db.scalars(select(model.id).where(column < limit).limit(BATCH)).all():
            db.execute(delete(model).where(model.id.in_(ids)).execution_options(synchronize_session=False))
            db.commit()


def sweep_once(now: datetime | None = None) -> bool:
    """False when another process is at it."""
    now = now or datetime.now(timezone.utc)
    with only_one(LOCK) as mine:
        if not mine:
            return False
        with SessionLocal() as db:
            fold(db, now)
            fold_1_0(db, now)
            prune(db, now)
        return True
