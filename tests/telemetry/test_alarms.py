"""Threshold alarms on samples."""
from datetime import timedelta


def alarm(tm, **kw):
    body = {"name": "a", "metric_type": "cpu_percent", "comparison": ">", "threshold": 50, "period": 300, **kw}
    r = tm.post("/telemetry/alarms", json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def evaluate(tm, at=None):
    with tm.m.db.SessionLocal() as db:
        return tm.m.alarms.evaluate_alarms(db, at or tm.now)


def states(tm):
    return {a["name"]: a["state"] for a in tm.get("/telemetry/alarms").json()}


def test_states_and_events(tm, monkeypatch):
    events = []
    monkeypatch.setattr(tm.m.alarms, "_publish", lambda a, old, v: events.append((a.name, old, a.state, v)))
    tm.put_sample(cpu_percent=90, disk_read_iops=3)
    alarm(tm, name="hot", threshold=80)
    alarm(tm, name="cold", comparison="<")
    alarm(tm, name="none", metric_type="memory_used_mb")
    alarm(tm, name="disk", metric_type="disk_read_iops", threshold=1)
    assert evaluate(tm) == 3
    assert states(tm) == {"hot": "alarm", "cold": "ok", "none": "insufficient_data", "disk": "alarm"}
    assert ("hot", "insufficient_data", "alarm", 90) in events and evaluate(tm) == 0


def test_breaches_in_a_row_history_and_deletion(tm, monkeypatch):
    monkeypatch.setattr(tm.m.alarms, "_publish", lambda *a: None)
    a = alarm(tm, evaluation_periods=2, statistic="max")
    tm.put_sample(at=tm.now, cpu_percent=90)
    evaluate(tm)
    assert states(tm) == {"a": "insufficient_data"}
    evaluate(tm, tm.now + timedelta(seconds=10))
    assert states(tm) == {"a": "alarm"}
    history = tm.get(f"/telemetry/alarms/{a}/history").json()
    assert [(h["old_state"], h["new_state"], h["value"]) for h in history] == [("insufficient_data", "alarm", 90)]
    evaluate(tm, tm.now + timedelta(seconds=400))
    assert states(tm) == {"a": "insufficient_data"}
    assert tm.delete(f"/telemetry/alarms/{a}").status_code == 204 and tm.get("/telemetry/alarms").json() == []


def test_a_metric_that_does_not_exist_is_refused(tm):
    r = tm.post("/telemetry/alarms", json={"name": "a", "metric_type": "cpu_util", "comparison": ">", "threshold": 1})
    assert r.status_code == 400
