"""What changes a scaling group by itself: the CPU target, schedules, webhooks and alarms with more than one server."""
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

import pytest
from shared.auth_middleware import require_auth
from services.orchestration_worker.app import main as w

from tests.orchestration.test_history_internal import MEMBER, env  # noqa: F401
from tests.orchestration.test_scaling_changes import INTERNAL, cloud, warm  # noqa: F401

UTC = timezone.utc
at = lambda text: datetime.fromisoformat(text).replace(tzinfo=UTC)   # noqa: E731


def ids(c, g):
    return [m["server_id"] for m in c.members(g)]


# ---- the CPU target ----

def busy(c, g, *cpu):
    c.cpu = dict(zip(ids(c, g), cpu))


def test_the_load_says_how_many_servers_are_needed(cloud):  # noqa: F811
    g = cloud.make_group(min_instances=2, max_instances=8, target_cpu_percent=50)
    warm(cloud, g)
    busy(cloud, g, 100, 100)
    cloud.rounds()
    assert len(ids(cloud, g)) == 4 and cloud.show(g)["desired_instances"] == 4


def test_a_high_load_stops_at_the_maximum(cloud):  # noqa: F811
    g = cloud.make_group(min_instances=2, max_instances=3, target_cpu_percent=20)
    warm(cloud, g)
    busy(cloud, g, 100, 100)
    cloud.rounds()
    assert len(ids(cloud, g)) == 3 and cloud.show(g)["problem"] is None


def test_a_group_gets_smaller_only_when_the_others_can_carry_the_load(cloud):  # noqa: F811
    g = cloud.make_group(min_instances=1, desired_instances=3, target_cpu_percent=60)
    warm(cloud, g)
    busy(cloud, g, 39, 39, 39)   # two would have 58.5 %, and soon be three again
    cloud.rounds()
    assert len(ids(cloud, g)) == 3
    busy(cloud, g, 30, 30, 30)
    cloud.rounds()
    assert len(ids(cloud, g)) == 2


def test_a_server_that_starts_does_not_count(cloud):  # noqa: F811
    g = cloud.make_group(min_instances=1, target_cpu_percent=50)
    busy(cloud, g, 100)   # it boots
    cloud.rounds(2)
    assert len(ids(cloud, g)) == 1
    warm(cloud, g)
    assert len(ids(cloud, g)) == 2


def test_the_average_of_five_minutes_counts(monkeypatch):
    asked = []

    class R:
        status_code = 200

        def json(self):
            return [{"value": v} for v in (100, 10, 10)]
    monkeypatch.setattr(w, "_peer", lambda service: "http://t")
    monkeypatch.setattr(w.requests, "get", lambda url, **kw: asked.append(url) or R())
    now = datetime.now(UTC)
    assert w._get_instance_cpu([{"server_id": "s1", "ready_at": (now - timedelta(seconds=60)).isoformat()}, {"server_id": "s2", "ready_at": "2026-01-01T00:00:00"}]) == [40, 40]
    since = [datetime.fromisoformat(unquote(u.split("since=")[1].split("&")[0])) for u in asked]
    assert abs((now - since[0]).total_seconds() - 60) < 5 and abs((now - since[1]).total_seconds() - 300) < 5


# ---- more than one server ----

def ask(c, g, action="scale_out", **more):
    return c.env.client.post(f"/internal/scaling-groups/{g['id']}/scale", json={"project_id": "p1", "action": action, "reason": "Alarm", **more}, headers=INTERNAL)


@pytest.mark.parametrize("before, action, more, after", [
    (3, "scale_out", {}, 4), (3, "scale_out", {"amount": 3}, 6), (3, "scale_out", {"amount": 50, "unit": "percent"}, 5), (3, "scale_out", {"amount": 9}, 8),
    (1, "scale_out", {"amount": 10, "unit": "percent"}, 2), (5, "scale_in", {"amount": 2}, 3), (5, "scale_in", {"amount": 50, "unit": "percent"}, 3),
    (3, "scale_in", {"amount": 100, "unit": "percent"}, 1), (3, "scale_in", {"amount": 10, "unit": "percent"}, 2)])
def test_an_alarm_changes_the_group_by_several(cloud, before, action, more, after):  # noqa: F811
    g = cloud.make_group(min_instances=1, max_instances=8, desired_instances=before)
    warm(cloud, g)
    assert ask(cloud, g, action, **more).status_code == 202
    assert len(ids(cloud, g)) == cloud.show(g)["desired_instances"] == after
    assert ask(cloud, g, action, **more).status_code == 409   # the cooldown


def test_at_its_limit_a_group_says_so(cloud):  # noqa: F811
    g = cloud.make_group(min_instances=1, max_instances=2, desired_instances=2)
    warm(cloud, g)
    r = ask(cloud, g, amount=3)
    assert r.status_code == 409 and "max_instances limit (2)" in r.json()["detail"]
    assert [ask(cloud, g, **x).status_code for x in ({"amount": 0}, {"unit": "vms"}, {"action": "scale_in", "amount": 101, "unit": "percent"})] == [422] * 3


# ---- cron ----

@pytest.mark.parametrize("cron, zone, after, then", [
    ("0 8 * * 1-5", "UTC", "2027-01-01T08:00", "2027-01-04T08:00"),              # a Friday, at that minute
    ("0 8 * * mon-fri", "Asia/Jakarta", "2027-01-04T00:59", "2027-01-04T01:00"),
    ("*/15 9-10 * * *", "UTC", "2027-01-01T09:46", "2027-01-01T10:00"),
    ("5,35 * * * *", "UTC", "2027-01-01T23:36", "2027-01-02T00:05"),
    ("0 0 1 jan,jul *", "UTC", "2027-01-01T00:00", "2027-07-01T00:00"),
    ("0 0 13 * 5", "UTC", "2027-01-01T00:00", "2027-01-08T00:00"),               # a 13th or a Friday, as cron has it
    ("0 0 * * 7", "UTC", "2027-01-01T00:00", "2027-01-03T00:00"),                # Sunday is 0 and 7
    ("0 0 29 2 *", "UTC", "2027-01-01T00:00", "2028-02-29T00:00"),
    ("30 2 * * *", "Europe/Berlin", "2027-03-27T12:00", "2027-03-28T01:30"),     # that night has no 2:30; it is 3:30 then
    ("30 2 * * *", "Europe/Berlin", "2027-10-31T00:30", "2027-11-01T01:30"),     # and this one has two: only the first counts
    ("10-20/5 0 * * *", "UTC", "2027-01-01T00:16", "2027-01-01T00:20"),
])
def test_when_a_schedule_is_due(cron, zone, after, then):
    from services.orchestration.app import schedules
    assert schedules.following(cron, zone, at(after)) == at(then)


def add(c, g, **body):
    return c.env.client.post(f"/scaling-groups/{g['id']}/schedules", json=body)


@pytest.mark.parametrize("body, what", [
    ({"cron": "0 8 * *", "min_instances": 1}, "five fields"), ({"cron": "61 8 * * *", "min_instances": 1}, "61"), ({"cron": "0 8 * * 5-1", "min_instances": 1}, "5-1"),
    ({"cron": "*/0 * * * *", "min_instances": 1}, "*/0"), ({"cron": "0 0 31 2 *", "min_instances": 1}, "never"), ({"cron": "0 8 * * x", "min_instances": 1}, "x"),
    ({"cron": "0 8 * * *", "timezone": "Mars/Base", "min_instances": 1}, "Mars/Base"), ({"cron": "0 8 * * *", "timezone": "Europe", "min_instances": 1}, "Europe"),
    ({"cron": "0 8 * * *", "timezone": "../../etc/passwd", "min_instances": 1}, "time zone"), ({"cron": "0 8 * * *"}, "min_instances"),
    ({"cron": "0 8 * * *", "min_instances": 3, "max_instances": 2}, "more than"), ({"cron": "0 8 * * *", "min_instances": 3, "desired_instances": 2}, "desired_instances"),
    ({"cron": "0 8 * * *", "max_instances": 1001}, "1000"), ({"cron": "٥ 8 * * *", "min_instances": 1}, "٥"), ({"cron": "0,,1 8 * * *", "min_instances": 1}, "0,,1")])
def test_a_schedule_that_makes_no_sense(cloud, body, what):  # noqa: F811
    r = add(cloud, cloud.make_group(), **body)
    assert r.status_code == 422 and what in r.text, r.text


# ---- schedules ----

def due(c, *ids):
    """These schedules were due a moment ago, in this order."""
    with c.env.m.SessionLocal() as db:
        for n, i in enumerate(ids):
            db.get(c.env.m.GroupSchedule, i).next_at = datetime.now(UTC) - timedelta(seconds=100 - n)
        db.commit()


def test_a_schedule_changes_the_limits_and_with_them_the_servers(cloud):  # noqa: F811
    g = cloud.make_group(min_instances=1, max_instances=3)
    s = add(cloud, g, cron="0 8 * * 1-5", timezone="Asia/Jakarta", min_instances=4, max_instances=8)
    assert s.status_code == 201
    s = s.json()
    assert (s["cron"], s["timezone"], s["last_at"], s["problem"]) == ("0 8 * * 1-5", "Asia/Jakarta", None, None)
    cloud.rounds()
    assert len(ids(cloud, g)) == 1
    due(cloud, s["id"])
    cloud.events.clear()
    cloud.rounds()
    now = cloud.show(g)
    assert (now["min_instances"], now["max_instances"], now["desired_instances"], len(ids(cloud, g))) == (4, 8, 4, 4)
    after = cloud.env.client.get(f"/scaling-groups/{g['id']}/schedules").json()[0]
    assert after["last_at"] and datetime.fromisoformat(after["next_at"]).replace(tzinfo=UTC) > datetime.now(UTC)
    assert [k for k, _ in cloud.events] == ["scaling_group.update", "scaling_group.scale"]
    assert "0 8 * * 1-5" in cloud.events[0][1]["reason"] and "0 8 * * 1-5" in cloud.history(g)[0]["reason"]


def test_a_schedule_that_was_missed_is_made_up_for_once_and_in_order(cloud):  # noqa: F811
    g = cloud.make_group(min_instances=1, max_instances=5)
    up, down = add(cloud, g, cron="0 8 * * *", min_instances=4).json(), add(cloud, g, cron="0 18 * * *", min_instances=1, desired_instances=2).json()
    due(cloud, up["id"], down["id"])
    cloud.rounds(2)
    assert (cloud.show(g)["min_instances"], cloud.show(g)["desired_instances"]) == (1, 2)
    due(cloud, down["id"], up["id"])
    cloud.rounds(2)
    assert (cloud.show(g)["min_instances"], cloud.show(g)["desired_instances"]) == (4, 4)


def test_only_one_controller_does_a_schedule(cloud, monkeypatch):  # noqa: F811
    from services.orchestration.app import schedules
    g = cloud.make_group(min_instances=1, max_instances=5)
    due(cloud, add(cloud, g, cron="0 8 * * *", desired_instances=3).json()["id"])
    real, inside = cloud.s._locked, []

    def locked(db, group_id):   # another one was faster by a moment
        if not inside:
            inside.append(1)
            schedules.run_due(group_id)
            cloud.scale(g, 2)
        return real(db, group_id)
    monkeypatch.setattr(cloud.s, "_locked", locked)
    schedules.run_due(g["id"])
    assert cloud.show(g)["desired_instances"] == 2


def test_a_schedule_that_does_not_fit_any_more_says_so(cloud):  # noqa: F811
    g = cloud.make_group(min_instances=1, max_instances=5)
    s = add(cloud, g, cron="0 8 * * *", min_instances=4).json()
    cloud.set(g, max_instances=3)
    due(cloud, s["id"])
    cloud.rounds()
    s = cloud.env.client.get(f"/scaling-groups/{g['id']}/schedules").json()[0]
    assert "min_instances (4) is more than max_instances (3)" in s["problem"] and cloud.show(g)["min_instances"] == 1
    cloud.set(g, max_instances=6)
    due(cloud, s["id"])
    cloud.rounds()
    assert cloud.env.client.get(f"/scaling-groups/{g['id']}/schedules").json()[0]["problem"] is None and cloud.show(g)["min_instances"] == 4


def test_schedules_belong_to_their_group(cloud):  # noqa: F811
    client = cloud.env.client
    g, h = cloud.make_group(), cloud.make_group(name="other")
    s = add(cloud, g, cron="0 8 * * *", min_instances=1).json()
    assert client.get(f"/scaling-groups/{h['id']}/schedules").json() == []
    assert client.delete(f"/scaling-groups/{h['id']}/schedules/{s['id']}").status_code == 404
    cloud.env.as_({**MEMBER, "project_id": "p2"})
    assert client.get(f"/scaling-groups/{g['id']}/schedules").status_code == 404 and add(cloud, g, cron="0 8 * * *", min_instances=1).status_code == 404
    cloud.env.as_(MEMBER)
    assert client.delete(f"/scaling-groups/{g['id']}/schedules/{s['id']}").status_code == 204
    assert client.get(f"/scaling-groups/{g['id']}/schedules").json() == []
    for n in range(20):
        assert add(cloud, g, cron=f"{n} 8 * * *", min_instances=1).status_code == 201
    assert add(cloud, g, cron="30 8 * * *", min_instances=1).status_code == 409


# ---- webhooks ----

def hook(c, g, **body):
    r = c.env.client.post(f"/scaling-groups/{g['id']}/webhooks", json={"change": "add", **body})
    assert r.status_code == 201, r.text
    return r.json()


def call(c, made):
    login = c.env.m.app.dependency_overrides.pop(require_auth)   # whoever calls has no account
    try:
        return c.env.client.post(made["url"][made["url"].index("/scaling-webhooks/"):], headers={"Authorization": ""})
    finally:
        c.env.m.app.dependency_overrides[require_auth] = login


@pytest.fixture
def web(cloud, monkeypatch):  # noqa: F811
    monkeypatch.setattr(cloud.s.catalog, "public_url", lambda service: "https://cloud.example/orchestration/", raising=False)
    return cloud


def test_who_has_the_address_can_do_that_one_change(web):
    g = web.make_group(min_instances=1, max_instances=8)
    warm(web, g)
    made = hook(web, g, name="ci", amount=2)
    assert made["url"].startswith("https://cloud.example/orchestration/scaling-webhooks/")
    r = call(web, made)
    assert r.status_code == 202 and r.json() == {"status": "requested"}
    assert len(ids(web, g)) == 3 and "ci" in web.history(g)[0]["reason"]
    assert call(web, made).status_code == 409   # the cooldown
    listed = web.env.client.get(f"/scaling-groups/{g['id']}/webhooks").json()
    assert [(x["name"], x["change"], x["amount"], x["unit"]) for x in listed] == [("ci", "add", 2, "servers")] and "url" not in listed[0]
    assert listed[0]["last_called_at"] and "less than 300 s ago" in listed[0]["last_result"]
    token = made["url"].rsplit("/", 1)[1]
    with web.env.m.SessionLocal() as db:
        kept = db.get(web.env.m.GroupWebhook, made["id"])
        assert len(token) >= 40 and token not in str({c.key: getattr(kept, c.key) for c in kept.__table__.columns})


def test_an_address_that_is_not_there_any_more(web):
    g = web.make_group()
    made = hook(web, g)
    assert web.env.client.get(made["url"][made["url"].index("/scaling-webhooks/"):]).status_code == 405   # a preview of a link changes nothing
    assert call(web, {"url": "/scaling-webhooks/" + "x" * 43}).status_code == 404
    assert web.env.client.delete(f"/scaling-groups/{web.make_group(name='other')['id']}/webhooks/{made['id']}").status_code == 404
    assert web.env.client.delete(f"/scaling-groups/{g['id']}/webhooks/{made['id']}").status_code == 204
    assert call(web, made).status_code == 404


def test_only_so_many_calls_a_minute(web):
    g = web.make_group(min_instances=0, max_instances=5)
    made, other = hook(web, g), hook(web, g)
    assert [call(web, made).status_code for _ in range(12)].count(429) == 2
    r = call(web, made)
    assert r.status_code == 429 and 0 < int(r.headers["Retry-After"]) <= 60 and call(web, other).status_code == 409
    with web.env.m.SessionLocal() as db:
        x = db.get(web.env.m.GroupWebhook, made["id"])
        x.window_at -= timedelta(seconds=61)
        db.commit()
    assert call(web, made).status_code == 409


def test_a_group_takes_its_webhooks_and_schedules_along(web):
    g = web.make_group()
    made = hook(web, g)
    add(web, g, cron="0 8 * * *", min_instances=1)
    web.env.client.delete(f"/scaling-groups/{g['id']}")
    assert call(web, made).status_code == 404
    with web.env.m.SessionLocal() as db:
        assert db.query(web.env.m.GroupWebhook).count() == db.query(web.env.m.GroupSchedule).count() == 0


def test_webhooks_that_make_no_sense(web):
    g = web.make_group()
    for body in ({"change": "double"}, {"change": "add", "amount": 0}, {"change": "remove", "amount": 200, "unit": "percent"}, {"change": "add", "name": ""}):
        assert web.env.client.post(f"/scaling-groups/{g['id']}/webhooks", json=body).status_code == 422, body
    for _ in range(20):
        hook(web, g)
    assert web.env.client.post(f"/scaling-groups/{g['id']}/webhooks", json={"change": "add"}).status_code == 409


def test_without_a_public_address_it_is_the_one_that_was_asked(cloud, monkeypatch):  # noqa: F811
    from shared import catalog

    def none(service):
        raise catalog.CatalogError("no")
    monkeypatch.setattr(cloud.s.catalog, "public_url", none, raising=False)
    assert hook(cloud, cloud.make_group())["url"].startswith("http://testserver/scaling-webhooks/")


def test_how_many_servers_work(cloud):  # noqa: F811
    g = cloud.make_group(min_instances=2)
    assert cloud.show(g)["active_count"] == 2
