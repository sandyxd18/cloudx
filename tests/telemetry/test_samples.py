"""Samples: one row per resource and time, folded into hours, and read back over any range."""
import math
from datetime import timedelta

import pytest
from tests.telemetry.conftest import INTERNAL

ADMIN = {"sub": "root", "project_id": "adm", "role": "admin"}


def rows(tm, model):
    with tm.m.db.SessionLocal() as db:
        return db.query(model).all()


# ── ingestion ─────────────────────────────────────────────────────────────────

def test_a_sample_is_one_row_and_a_repeated_one_is_not_stored_again(tm):
    assert tm.put_sample(cpu_percent=12.5, net_rx_bytes=100) == 1
    assert tm.put_sample(cpu_percent=99) == 0
    s, = rows(tm, tm.m.models.Sample)
    assert (s.resource_type, s.resource_id, s.project_id, s.metrics) == ("server", "s1", "p1", {"cpu_percent": 12.5, "net_rx_bytes": 100})


def test_a_sample_of_the_future_gets_the_time_of_now(tm):
    tm.put_sample(at=tm.ago(days=-3), cpu_percent=1)
    assert tm.m.store.utc(rows(tm, tm.m.models.Sample)[0].timestamp) < tm.ago(minutes=-5)


@pytest.mark.parametrize("bad", [
    {"metrics": {}}, {"metrics": {"a b": 1}}, {"metrics": {"x" * 33: 1}}, {"metrics": {"cpu_percent": "much"}}, {"resource_type": "bucket"},
    {"resource_id": ""}, {"resource_id": "x" * 65}])
def test_samples_that_are_refused(tm, bad):
    body = {"resource_type": "server", "resource_id": "s1", "metrics": {"cpu_percent": 1}, **bad}
    assert tm.post("/telemetry/samples", headers=INTERNAL, json=[body]).status_code == 422
    body = '[{"resource_type": "server", "resource_id": "s1", "metrics": {"cpu_percent": NaN}}]'
    assert tm.post("/telemetry/samples", headers=INTERNAL, content=body).status_code == 422


def test_a_worker_of_1_0_still_delivers(tm):
    batch = [{"instance_id": i, "project_id": "p1", "metric_type": m, "value": v, "unit": "%", "host": "n1"}
             for i in ("s1", "s2") for m, v in (("cpu_percent", 5), ("disk_read_iops", 7))]
    assert tm.post("/telemetry/metrics/batch", headers=INTERNAL, json=batch).json() == {"ingested": 4}
    assert sorted((s.resource_id, s.host, tuple(sorted(s.metrics.items()))) for s in rows(tm, tm.m.models.Sample)) == [
        (i, "n1", (("cpu_percent", 5), ("disk_read_iops", 7))) for i in ("s1", "s2")]


# ── reading ───────────────────────────────────────────────────────────────────

def test_stats_of_each_resource(tm):
    for minutes, cpu in ((50, 10), (30, 20), (1, 60)):
        tm.put_sample(at=tm.ago(minutes=minutes), cpu_percent=cpu, memory_used_mb=100)
    tm.put_sample("s2", cpu_percent=5)
    tm.put_sample("v1", kind="volume", volume_read_iops=3)
    got = {(r["resource_id"], r["metric_type"]): r for r in tm.read("stats", hours=1)}
    assert set(got) == {("s1", "cpu_percent"), ("s1", "memory_used_mb"), ("s2", "cpu_percent"), ("v1", "volume_read_iops")}
    r = got["s1", "cpu_percent"]
    assert (r["avg"], r["min"], r["max"], r["count"], r["last"], r["unit"], r["instance_id"], r["resource_type"]) == (30, 10, 60, 3, 60, "%", "s1", "server")
    assert [r["resource_id"] for r in tm.read("stats", resource_type="volume")] == ["v1"]
    assert [r["resource_id"] for r in tm.read("stats", metric_type="cpu_percent", instance_id="s2")] == ["s2"]


def test_a_project_sees_its_own_metrics(tm, monkeypatch):
    for p in ("p1", "p2", "p3", None):
        tm.put_sample(f"s-{p}", project=p, cpu_percent=1)
    see = lambda **q: {r["resource_id"] for r in tm.read("stats", **q)}  # noqa: E731
    assert see() == {"s-p1"} and see(project_id="p2") == set() and see(resource_id="s-p2") == set()
    assert len(tm.read("series", metric_type="cpu_percent")) == 1 and tm.read("series", metric_type="cpu_percent")[0]["count"] == 1
    assert tm.get("/telemetry/instances/s-p2/stats").status_code == 404
    monkeypatch.setattr("shared.domain.domain_projects", lambda d: ["p1", "p2"])
    tm.who = {"sub": "d", "project_id": "p1", "role": "member", "domain_admin": True, "domain_id": "d1"}
    assert see() == {"s-p1", "s-p2"} and see(project_id="p2") == {"s-p2"} and see(project_id="p3") == set()
    tm.who = ADMIN
    assert see() == {"s-p1", "s-p2", "s-p3", "s-None"} and see(project_id="p3") == {"s-p3"}


def test_a_series_over_all_resources_and_over_one(tm):
    at = tm.now.replace(second=0, microsecond=0) - timedelta(minutes=10)
    for rid, cpu in (("s1", 10), ("s2", 30)):
        tm.put_sample(rid, at=at, cpu_percent=cpu)
        tm.put_sample(rid, at=at + timedelta(seconds=30), cpu_percent=cpu)
    p, = tm.read("series", metric_type="cpu_percent")
    assert (p["avg"], p["min"], p["max"], p["count"]) == (20, 10, 30, 4) and p["timestamp"].startswith(at.strftime("%Y-%m-%dT%H:%M:00"))
    assert [x["avg"] for x in tm.read("series", metric_type="cpu_percent", resource_id="s2", granularity="raw")] == [30, 30]
    assert tm.get("/telemetry/series", params={"metric_type": "cpu_percent", "granularity": "raw"}).status_code == 400
    assert tm.get("/telemetry/series", params={"metric_type": 'x"; drop'}).status_code == 422
    assert tm.read("series", metric_type="not_measured") == []


def test_single_values(tm):
    tm.put_sample(at=tm.ago(minutes=9), cpu_percent=1, net_rx_bytes=2)
    tm.put_sample(at=tm.ago(minutes=1), cpu_percent=3)
    got = tm.read("metrics", instance_id="s1", metric_type="cpu_percent", limit=10)
    assert [(r["value"], r["unit"], r["instance_id"]) for r in got] == [(3, "%", "s1"), (1, "%", "s1")]
    assert tm.read("metrics", metric_type="cpu_percent", since=tm.ago(minutes=5).isoformat())[0]["value"] == 3
    assert len(tm.read("metrics")) == 3 and [r["value"] for r in tm.read("metrics", limit=1, offset=1)] == [1]
    assert [s["metrics"] for s in tm.read("samples")] == [{"cpu_percent": 3}, {"cpu_percent": 1, "net_rx_bytes": 2}]


def test_prometheus_gets_the_newest_value_once(tm, monkeypatch):
    monkeypatch.setattr(tm.m.main, "check_metrics_token", lambda request: None)
    tm.put_sample(at=tm.ago(minutes=2), cpu_percent=1)
    tm.put_sample(at=tm.ago(minutes=1), cpu_percent=2)
    tm.put_sample("gone", at=tm.ago(minutes=9), cpu_percent=7)
    tm.put_sample('a"b\\', project=None, kind="volume", volume_read_iops=3)
    lines = [x for x in tm.get("/metrics").text.splitlines() if not x.startswith("#")]
    assert len(lines) == 2
    assert lines[0].startswith('cloudx_metric{instance_id="s1",resource_type="server",project_id="p1",metric_type="cpu_percent"} 2.0 ') or lines[1].startswith('cloudx_metric{instance_id="s1"')
    assert any('instance_id="a\\"b\\\\"' in x for x in lines)


def test_the_types_of_metrics(tm):
    types = {t["name"]: t for t in tm.read("metric-types")}
    assert types["disk_read_iops"]["unit"] == "iops" and types["lb_requests"]["resource_type"] == "load_balancer"


# ── hours and retention ───────────────────────────────────────────────────────

def test_an_hour_is_folded_when_it_is_over_and_only_once(tm):
    start = tm.m.store.hour_of(tm.now) - timedelta(hours=3)
    for minutes, cpu in ((0, 10), (30, 20), (59, 60)):
        tm.put_sample(at=start + timedelta(minutes=minutes), cpu_percent=cpu, net_rx_bytes=1)
    tm.put_sample(at=start + timedelta(minutes=60), cpu_percent=99)
    for _ in range(3):
        tm.sweep(start + timedelta(minutes=80))
    h, = rows(tm, tm.m.models.Hourly)
    assert h.metrics == {"cpu_percent": [30.0, 10, 60, 3], "net_rx_bytes": [1.0, 1, 1, 3]}
    assert (h.resource_type, h.project_id, tm.m.store.utc(h.bucket)) == ("server", "p1", start)
    tm.sweep(start + timedelta(minutes=74 + 60))         # the next hour is not over for long enough
    assert len(rows(tm, tm.m.models.Hourly)) == 1
    tm.sweep(start + timedelta(minutes=76 + 60))
    assert len(rows(tm, tm.m.models.Hourly)) == 2


def test_a_long_range_joins_the_hours_and_what_is_not_folded_yet(tm):
    for hours, cpu in ((24 * 20, 10), (24 * 8, 20), (30, 30), (0, 80)):
        tm.put_sample(at=tm.ago(hours=hours), cpu_percent=cpu)
    before = tm.read("stats", hours=720)
    tm.sweep()
    assert len(rows(tm, tm.m.models.Sample)) == 2                                          # older than 7 days: only the hours are left
    r, = tm.read("stats", hours=720)
    assert (r["avg"], r["min"], r["max"], r["count"], r["last"]) == (35, 10, 80, 4, 80)
    assert [(b["avg"], b["count"]) for b in before] == [(35, 4)]
    points = tm.read("series", metric_type="cpu_percent", hours=720)
    assert [p["avg"] for p in points] == [10, 20, 30, 80]
    assert sum(p["count"] for p in tm.read("series", metric_type="cpu_percent", hours=8760)) == 4
    assert [p["avg"] for p in tm.read("rollups", metric_type="cpu_percent", days=30, granularity="day")] == [10, 20, 30, 80]
    assert tm.read("instances/s1/stats", hours=720)["metrics"]["cpu_percent"]["count"] == 4


def test_old_hours_go(tm):
    tm.put_sample(at=tm.ago(days=400), cpu_percent=1)
    tm.put_sample(at=tm.ago(days=300), cpu_percent=1)
    tm.sweep()
    assert len(rows(tm, tm.m.models.Hourly)) == 1 and rows(tm, tm.m.models.Sample) == []


def test_the_rows_of_1_0_move_to_the_hours(tm):
    M, R = tm.m.models.TelemetryMetric, tm.m.models.TelemetryRollup
    hour = tm.m.store.hour_of(tm.ago(days=2))
    with tm.m.db.SessionLocal() as db:
        db.add_all([M(instance_id="s1", project_id="p1", metric_type=m, value=v, timestamp=hour + timedelta(minutes=i))
                    for i, (m, v) in enumerate((("cpu_percent", 10), ("cpu_percent", 30), ("net_rx_bytes", 5)))])
        db.add(M(instance_id="s1", project_id="p1", metric_type="cpu_percent", value=70, timestamp=tm.now))   # an old API still runs
        db.add(R(instance_id="s1", project_id="p1", metric_type="cpu_percent", bucket=hour, avg_value=50, min_value=1, max_value=90, samples=2))
        db.add(R(instance_id="s2", project_id="p1", metric_type="cpu_percent", bucket=tm.m.store.hour_of(tm.ago(days=30)), avg_value=5, min_value=5, max_value=5, samples=9))
        db.commit()
    tm.put_sample(at=hour + timedelta(minutes=50), cpu_percent=40)
    for _ in range(2):
        tm.sweep()
    got = {(h.resource_id, h.resource_type): h.metrics for h in rows(tm, tm.m.models.Hourly)}
    assert got == {("s1", "server"): {"cpu_percent": [36.0, 1, 90, 5], "net_rx_bytes": [5.0, 5, 5, 1]}, ("s2", "server"): {"cpu_percent": [5, 5, 5, 9]}}
    assert [m.value for m in rows(tm, M)] == [70] and rows(tm, R) == []


def test_merging_statistics(tm):
    assert tm.m.store.merged(None, [1, 1, 1, 1]) == [1, 1, 1, 1]
    a, low, high, n = tm.m.store.merged([10, 5, 20, 3], [30, 1, 40, 1])
    assert math.isclose(a, 15) and (low, high, n) == (1, 40, 4)
