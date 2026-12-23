"""Alarms: when they fire, what they look at, and how they are changed."""
from datetime import timedelta

import pytest


def alarm(tm, **kw):
    body = {"name": "a", "metric_type": "cpu_percent", "comparison": ">", "threshold": 50, "period": 60, **kw}
    if "combine" in kw:
        body = {"name": "a", **kw}
    r = tm.post("/telemetry/alarms", json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def evaluate(tm, seconds=0):
    with tm.m.db.SessionLocal() as db:
        return tm.m.alarms.evaluate_alarms(db, tm.now + timedelta(seconds=seconds))


def periods(tm, *values, rid="s1", period=60, metric="cpu_percent", **kw):
    """One sample in the middle of each period; the last value is of the period that ends now."""
    for i, v in enumerate(reversed(values)):
        if v is not None:
            tm.put_sample(rid, at=tm.ago(seconds=period * i + period / 2), **{metric: v}, **kw)


def show(tm, a):
    return tm.get(f"/telemetry/alarms/{a}").json()


@pytest.fixture(autouse=True)
def events(tm, monkeypatch):
    got = []
    monkeypatch.setattr(tm.m.alarms, "_send_event", got.append)
    return got


# ── when ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("values, state", [
    ((90, 90, 90), "alarm"),
    ((10, 90, 90), "ok"),                    # two of three
    ((90, 90, 10), "ok"),
    ((90, 90, None), "insufficient_data"),   # nothing is known of the last one
    ((90, None, 90), "insufficient_data"),
    ((None, 90, 90), "insufficient_data"),
])
def test_it_fires_when_every_period_breaches(tm, values, state):
    periods(tm, *values)
    a = alarm(tm, evaluation_periods=3)
    evaluate(tm)
    for i in range(5):   # however often it is looked at
        evaluate(tm, 0.01 * i)
    assert show(tm, a)["state"] == state


def test_it_stays_until_the_last_period_is_good(tm):
    a = alarm(tm, evaluation_periods=2)
    periods(tm, 90, 90)
    evaluate(tm)
    assert show(tm, a)["state"] == "alarm"
    with tm.m.db.SessionLocal() as db:   # the period before is lost
        db.query(tm.m.models.Sample).delete()
        db.add(tm.m.models.Sample(resource_type="server", resource_id="s1", project_id="p1", timestamp=tm.now + timedelta(seconds=30), metrics={"cpu_percent": 90}))
        db.commit()
    evaluate(tm, 60)
    assert show(tm, a)["state"] == "alarm"
    with tm.m.db.SessionLocal() as db:
        db.add(tm.m.models.Sample(resource_type="server", resource_id="s1", project_id="p1", timestamp=tm.now + timedelta(seconds=90), metrics={"cpu_percent": 5}))
        db.commit()
    evaluate(tm, 120)
    got = show(tm, a)
    assert (got["state"], got["resources"]) == ("ok", [])


@pytest.mark.parametrize("statistic, threshold, fires", [("avg", 49, True), ("avg", 51, False), ("max", 89, True), ("min", 11, False), ("sum", 99, True), ("count", 1, True)])
def test_statistics(tm, statistic, threshold, fires):
    tm.put_sample(at=tm.ago(seconds=40), cpu_percent=10)
    tm.put_sample(at=tm.ago(seconds=10), cpu_percent=90)
    a = alarm(tm, statistic=statistic, threshold=threshold)
    evaluate(tm)
    assert show(tm, a)["state"] == ("alarm" if fires else "ok")


def test_long_periods_are_looked_at_less_often(tm):
    a, b = alarm(tm, name="long", period=3600), alarm(tm, name="short")
    looked = []
    judge = tm.m.alarms._judge
    tm.m.alarms._judge = lambda db, x, now, *more: looked.append(x.id) or judge(db, x, now, *more)
    for s in (0, 30, 60, 330, 360):
        evaluate(tm, s)
    assert (looked.count(a), looked.count(b)) == (2, 5)


def test_an_alarm_that_cannot_be_evaluated_does_not_stop_the_others(tm):
    periods(tm, 90)
    a, b = alarm(tm, name="bad"), alarm(tm, name="good")
    judge = tm.m.alarms._judge

    def broken(db, x, *more):
        if x.id == a:
            raise ValueError("broken")
        return judge(db, x, *more)
    tm.m.alarms._judge = broken
    assert evaluate(tm) == 1 and show(tm, b)["state"] == "alarm"


# ── what ─────────────────────────────────────────────────────────────────────

def test_targets(tm):
    periods(tm, 95, rid="busy")
    periods(tm, 1, rid="idle")
    periods(tm, 99, rid="other", project="p2")
    periods(tm, 99, rid="v1", kind="volume", metric="volume_read_iops")
    ids = {"mean": alarm(tm), "each": alarm(tm, target="each"), "one": alarm(tm, target="resource", resource_id="idle"), "old": alarm(tm, instance_id="busy"),
           "foreign": alarm(tm, instance_id="other"), "volume": alarm(tm, target="each", metric_type="volume_read_iops")}
    evaluate(tm)
    got = {k: show(tm, a) for k, a in ids.items()}
    assert {k: v["state"] for k, v in got.items()} == {"mean": "ok", "each": "alarm", "one": "ok", "old": "alarm", "foreign": "insufficient_data", "volume": "alarm"}
    assert {k: v["target"] for k, v in got.items()} == {"mean": "project", "each": "each", "one": "resource", "old": "resource", "foreign": "resource", "volume": "each"}
    assert (got["each"]["resources"], got["each"]["value"]) == (["busy"], 95) and "busy" in got["each"]["state_reason"]
    assert got["one"]["resource_id"] == got["one"]["instance_id"] == "idle"


def test_each_needs_all_periods_of_the_same_server(tm):
    periods(tm, 90, 10, rid="a")
    periods(tm, 10, 90, rid="b")
    a = alarm(tm, target="each", evaluation_periods=2)
    evaluate(tm)
    assert show(tm, a)["state"] == "ok"
    periods(tm, 90, 90, None, rid="c", period=60)   # one that stopped is no reason
    evaluate(tm)
    assert show(tm, a)["state"] == "ok"


def test_the_worst_server_comes_first(tm):
    for rid, v in (("a", 60), ("b", 99), ("c", 70)):
        periods(tm, v, rid=rid)
    high = alarm(tm, target="each")
    low = alarm(tm, target="each", comparison="<", threshold=65)
    evaluate(tm)
    assert show(tm, high)["resources"] == ["b", "c", "a"] and show(tm, low)["resources"] == ["a"] and show(tm, low)["value"] == 60


def test_a_scaling_group(tm, peers):
    peers.groups["g1"] = ("p1", ["a", "b"])
    peers.groups["g2"] = ("p2", ["a"])
    periods(tm, 90, rid="a")
    periods(tm, 30, rid="b")
    periods(tm, 1, rid="c")
    a = alarm(tm, target="group", group_id="g1")
    assert tm.post("/telemetry/alarms", json={"name": "x", "metric_type": "cpu_percent", "comparison": ">", "threshold": 1, "target": "group", "group_id": "g2"}).status_code == 404
    evaluate(tm)
    assert (show(tm, a)["state"], show(tm, a)["value"]) == ("alarm", 60)
    peers.down.add("orchestration")
    evaluate(tm, 30)
    assert show(tm, a)["state"] == "alarm"       # nothing is known, so nothing changes
    peers.down.clear()
    peers.groups["g1"] = ("p1", [])
    evaluate(tm, 60)
    assert show(tm, a)["state"] == "insufficient_data"
    del peers.groups["g1"]
    evaluate(tm, 90)
    assert "no longer exists" in show(tm, a)["state_reason"]


# ── combined ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("combine, members, state", [
    ("and", ("alarm", "alarm"), "alarm"), ("and", ("alarm", "ok"), "ok"), ("and", ("alarm", "insufficient_data"), "insufficient_data"),
    ("and", ("ok", "insufficient_data"), "ok"), ("or", ("alarm", "insufficient_data"), "alarm"), ("or", ("ok", "ok"), "ok"),
    ("or", ("ok", "insufficient_data"), "insufficient_data"),
])
def test_combined(tm, combine, members, state):
    ids = []
    for i, m in enumerate(members):
        ids.append(alarm(tm, name=f"m{i}", instance_id=f"s{i}"))
        if m != "insufficient_data":
            periods(tm, 90 if m == "alarm" else 10, rid=f"s{i}")
    a = alarm(tm, combine=combine, alarms=ids)
    evaluate(tm)   # the members are judged first
    got = show(tm, a)
    assert (got["state"], got["alarms"], got["metric_type"]) == (state, ids, None)


def test_a_member_that_is_off_says_nothing(tm):
    periods(tm, 90)
    one, two = alarm(tm, name="one"), alarm(tm, name="two")
    a = alarm(tm, combine="and", alarms=[one, two])
    evaluate(tm)
    assert show(tm, a)["state"] == "alarm"
    tm.patch(f"/telemetry/alarms/{two}", json={"enabled": False})
    evaluate(tm, 29)
    assert show(tm, a)["state"] == "insufficient_data"


def test_the_members_of_a_combined_alarm(tm):
    one, two = alarm(tm, name="one"), alarm(tm, name="two")
    a = alarm(tm, name="both", combine="or", alarms=[one, two])
    tm.who["project_id"] = "p2"
    foreign = alarm(tm)
    tm.who["project_id"] = "p1"
    for members, status in (([one, foreign], 404), ([one, a], 422), ([one], 422), ([one, one], 422), ([one] * 11, 422)):
        assert tm.post("/telemetry/alarms", json={"name": "x", "combine": "and", "alarms": members}).status_code == status, members
    r = tm.delete(f"/telemetry/alarms/{one}")
    assert r.status_code == 409 and "both" in r.json()["detail"]
    assert tm.patch(f"/telemetry/alarms/{a}", json={"alarms": [two, one], "combine": "and"}).json()["combine"] == "and"
    assert tm.delete(f"/telemetry/alarms/{a}").status_code == 204 and tm.delete(f"/telemetry/alarms/{one}").status_code == 204


# ── changing ─────────────────────────────────────────────────────────────────

def test_history_and_events(tm, events):
    periods(tm, 90)
    a = alarm(tm)
    evaluate(tm)
    evaluate(tm, 1)
    evaluate(tm, 200)
    history = tm.get(f"/telemetry/alarms/{a}/history").json()
    assert [(h["old_state"], h["new_state"], h["value"]) for h in history] == [("alarm", "insufficient_data", None), ("insufficient_data", "alarm", 90)]
    assert [(e["alarm_id"], e["old_state"], e["state"], e["project_id"]) for e in events] == [(a, "insufficient_data", "alarm", "p1"), (a, "alarm", "insufficient_data", "p1")]
    with tm.m.db.SessionLocal() as db:
        tm.m.alarms.forget(db, tm.now + timedelta(days=29))
        assert len(tm.get(f"/telemetry/alarms/{a}/history").json()) == 2
        tm.m.alarms.forget(db, tm.now + timedelta(days=31))
    assert tm.get(f"/telemetry/alarms/{a}/history").json() == []
    assert tm.delete(f"/telemetry/alarms/{a}").status_code == 204 and tm.get("/telemetry/alarms").json() == []


def test_a_changed_rule_starts_anew_and_a_new_name_does_not(tm):
    periods(tm, 90)
    a = alarm(tm)
    evaluate(tm)
    r = tm.patch(f"/telemetry/alarms/{a}", json={"name": "b"})
    assert (r.status_code, r.json()["name"], r.json()["state"]) == (200, "b", "alarm")
    r = tm.patch(f"/telemetry/alarms/{a}", json={"threshold": 95})
    assert (r.json()["threshold"], r.json()["state"]) == (95, "insufficient_data")
    evaluate(tm, 1)
    assert show(tm, a)["state"] == "ok"
    r = tm.patch(f"/telemetry/alarms/{a}", json={"target": "resource", "resource_id": "s1", "threshold": 80})
    assert (r.json()["target"], r.json()["instance_id"]) == ("resource", "s1")
    assert tm.patch(f"/telemetry/alarms/{a}", json={"target": "each"}).json()["instance_id"] is None


def test_an_alarm_that_is_off_is_not_looked_at_and_fires_again_when_it_is_on(tm, events):
    periods(tm, 90)
    a = alarm(tm)
    evaluate(tm)
    r = tm.patch(f"/telemetry/alarms/{a}", json={"enabled": False}).json()
    assert (r["enabled"], r["state"]) == (False, "insufficient_data")
    assert evaluate(tm, 1) == 0
    tm.patch(f"/telemetry/alarms/{a}", json={"enabled": True})
    assert evaluate(tm, 2) == 1 and [e["state"] for e in events] == ["alarm", "alarm"]


@pytest.mark.parametrize("change", [
    {"name": ""}, {"threshold": "nan"}, {"period": 30}, {"period": 3600, "evaluation_periods": 25}, {"evaluation_periods": 0}, {"comparison": "="},
    {"target": "resource"}, {"target": "group"}, {"target": "each", "instance_id": "s1"}, {"target": "group", "group_id": "g1", "metric_type": "lb_requests"},
    {"metric_type": None}, {"threshold": None}, {"combine": "and"}, {"alarms": ["x", "y"]}, {"name": "a\x00"},
])
def test_what_is_refused(tm, change):
    a = alarm(tm)
    body = {"name": "x", "metric_type": "cpu_percent", "comparison": ">", "threshold": 1}
    assert tm.post("/telemetry/alarms", json={**body, **change}).status_code == 422
    assert tm.patch(f"/telemetry/alarms/{a}", json=change).status_code == 422
    assert tm.patch(f"/telemetry/alarms/{a}", json={}).status_code == 422


def test_a_metric_that_does_not_exist_is_refused(tm):
    r = tm.post("/telemetry/alarms", json={"name": "a", "metric_type": "cpu_util", "comparison": ">", "threshold": 1})
    assert r.status_code == 400


def test_a_project_has_at_most_100(tm):
    for i in range(100):
        alarm(tm, name=f"a{i}")
    r = tm.post("/telemetry/alarms", json={"name": "a", "metric_type": "cpu_percent", "comparison": ">", "threshold": 1})
    assert r.status_code == 413 and "100" in r.json()["detail"]


def test_whose_project(tm, monkeypatch):
    from shared import domain
    monkeypatch.setattr(domain, "domain_projects", lambda d: ["p1", "p3"] if d == "d1" else [])
    body = {"name": "a", "metric_type": "cpu_percent", "comparison": ">", "threshold": 1}
    make = lambda project=None: tm.post("/telemetry/alarms", json={**body, "project_id": project}).status_code   # noqa: E731
    assert (make("p1"), make("p2")) == (201, 403)
    tm.who.update(role="admin")
    assert make("p2") == 201
    tm.who.update(scope_type="domain", domain_admin=True, domain_id="d1", project_id="")
    assert (make("p3"), make("p2"), make()) == (201, 403, 400)
    assert {a["project_id"] for a in tm.get("/telemetry/alarms").json()} == {"p1", "p3"}


def test_two_processes_do_not_evaluate_at_the_same_time(tm, monkeypatch):
    from contextlib import contextmanager

    @contextmanager
    def busy(key):
        yield False
    monkeypatch.setattr(tm.m.alarms, "only_one", busy)
    tm.who["role"] = "admin"
    assert tm.post("/telemetry/alarms/evaluate").status_code == 409
