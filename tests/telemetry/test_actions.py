"""What an alarm does when its state changes: webhooks, topics, scaling groups."""
import hashlib
import hmac
import json
from datetime import timedelta

import pytest

from tests.telemetry.test_alarms import evaluate, periods, show

BODY = {"name": "a", "metric_type": "cpu_percent", "comparison": ">", "threshold": 50, "period": 60}


@pytest.fixture(autouse=True)
def quiet(tm, monkeypatch):
    monkeypatch.setattr(tm.m.alarms, "_send_event", lambda e: None)
    ahead = [0]
    real = tm.m.models.now
    monkeypatch.setattr(tm.m.actions, "now", lambda: real() + timedelta(seconds=ahead[0]))
    tm.at = lambda s: ahead.__setitem__(0, s)


def make(tm, *actions, **kw):
    r = tm.post("/telemetry/alarms", json={**BODY, "actions": list(actions), **kw})
    assert r.status_code == 201, r.text
    return r.json()


def results(tm, a):
    return [(d["type"], d["status"], d["attempts"]) for d in tm.get(f"/telemetry/alarms/{a['id']}/deliveries").json()]


def test_a_signed_webhook(tm, hook):
    a = make(tm, {"on": "alarm", "type": "webhook", "url": hook.url}, {"on": "ok", "type": "webhook", "url": hook.url})
    secret = a["actions"][0]["secret"]
    assert secret and secret != a["actions"][1]["secret"] and "secret" not in show(tm, a["id"])["actions"][0]
    periods(tm, 90)
    evaluate(tm)
    evaluate(tm, 1)
    assert tm.m.actions.run_once() == 1
    (headers, raw), = hook.got
    body = json.loads(raw)
    assert headers["X-CloudX-Signature"] == "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    assert (body["alarm_id"], body["name"], body["state"], body["old_state"], body["value"]) == (a["id"], "a", "alarm", "insufficient_data", 90)
    assert body["delivery_id"] == headers["X-CloudX-Delivery-ID"] and results(tm, a) == [("webhook", "success", 1)]


def test_a_webhook_that_fails_is_tried_again(tm, hook):
    a = make(tm, {"on": "alarm", "type": "webhook", "url": hook.url})
    periods(tm, 90)
    evaluate(tm)
    hook.status = 500
    for at in (0, 11, 72, 373, 2174, 9000):
        tm.at(at)
        tm.m.actions.run_once()
    assert len(hook.got) == 5 and results(tm, a) == [("webhook", "failed", 5)]
    assert tm.get(f"/telemetry/alarms/{a['id']}/deliveries").json()[0]["error"] == "HTTP 500"


def test_a_sender_that_died_is_replaced(tm, hook):
    make(tm, {"on": "alarm", "type": "webhook", "url": hook.url})
    periods(tm, 90)
    evaluate(tm)
    job, = tm.m.actions.pick(10)
    assert tm.m.actions.pick(10) == []
    tm.at(91)
    again, = tm.m.actions.pick(10)
    tm.m.actions.finish(job, "success", 200, None)   # too late, it has another holder
    tm.m.actions.deliver(again)
    assert len(hook.got) == 1


def test_a_topic(tm, peers):
    a = make(tm, {"on": "alarm", "type": "topic", "topic": "news"})
    assert (a["actions"][0]["topic"], a["actions"][0]["topic_id"]) == ("news", "t1")
    periods(tm, 90)
    evaluate(tm)
    peers.answer = [(503, {}), (201, {})]
    tm.m.actions.run_once()
    tm.at(11)
    tm.m.actions.run_once()
    assert [(s, path, project, body["messages"][0]["body"]["state"]) for s, path, project, body in peers.sent] == [("messaging", "/topics/t1/messages", "p1", "alarm")] * 2
    assert results(tm, a) == [("topic", "success", 2)]
    peers.answer = (404, {"detail": "Topic not found"})
    evaluate(tm, 200)
    b = make(tm, {"on": "alarm", "type": "topic", "topic": "t1"}, name="b")
    evaluate(tm)
    tm.m.actions.run_once()
    d = tm.get(f"/telemetry/alarms/{b['id']}/deliveries").json()[0]
    assert (d["status"], d["error"]) == ("failed", "Topic not found")   # no use in trying again


def test_a_scaling_group_every_period_while_it_lasts(tm, peers):
    peers.groups["g1"] = ("p1", ["s1"])
    peers.answer = (202, {})
    a = make(tm, {"on": "alarm", "type": "scaling_group", "group_id": "g1", "change": "add"},
             {"on": "ok", "type": "scaling_group", "group_id": "g1", "change": "remove", "repeat": False})
    assert [x["repeat"] for x in a["actions"]] == [True, False]
    with tm.m.db.SessionLocal() as db:
        M = tm.m.models.Sample
        for s in range(-60, 300, 30):
            db.add(M(resource_type="server", resource_id="s1", project_id="p1", timestamp=tm.now + timedelta(seconds=s + 1), metrics={"cpu_percent": 90 if s < 150 else 1}))
        db.commit()
    for s in range(0, 300, 30):
        evaluate(tm, s)
        tm.at(s)
        tm.m.actions.run_once()
    assert [(service, path) for service, path, *_ in peers.sent] == [("orchestration", "/internal/scaling-groups/g1/scale")] * len(peers.sent)
    assert [body["action"] for *_, body in peers.sent] == ["scale_out"] * 3 + ["scale_in"] and {body["project_id"] for *_, body in peers.sent} == {"p1"}


def test_a_group_changes_by_several_servers_and_goes_by_its_name(tm, peers):
    peers.groups["g1"], peers.names["web"], peers.answer = ("p1", ["s1"]), "g1", (202, {})
    a = make(tm, {"on": "alarm", "type": "scaling_group", "group_id": "web", "change": "add", "amount": 50, "unit": "percent"},
             {"on": "ok", "type": "scaling_group", "group_id": "g1", "change": "remove"})
    assert [(x["group_id"], x["change"], x["amount"], x["unit"]) for x in a["actions"]] == [("g1", "add", 50, "percent"), ("g1", "remove", 1, "servers")]
    periods(tm, 90)
    evaluate(tm)
    tm.m.actions.run_once()
    service, path, project, body = peers.sent[0]
    assert (path, body["action"], body["amount"], body["unit"]) == ("/internal/scaling-groups/g1/scale", "scale_out", 50, "percent")
    a = make(tm, name="other", target="group", group_id="web")
    assert a["group_id"] == "g1"
    assert tm.patch(f"/telemetry/alarms/{a['id']}", json={"threshold": 3, "group_id": "web"}).json()["group_id"] == "g1"


def test_a_group_that_cannot_grow_now(tm, peers):
    peers.groups["g1"] = ("p1", ["s1"])
    peers.answer = (409, {"detail": "The group has 3 servers, its maximum"})
    a = make(tm, {"on": "alarm", "type": "scaling_group", "group_id": "g1", "change": "add"})
    periods(tm, 90)
    evaluate(tm)
    tm.m.actions.run_once()
    d = tm.get(f"/telemetry/alarms/{a['id']}/deliveries").json()[0]
    assert (d["status"], d["error"], d["attempts"]) == ("skipped", "The group has 3 servers, its maximum", 1)


def test_a_late_scaling_does_nothing_when_the_alarm_is_over(tm, peers):
    peers.groups["g1"] = ("p1", ["s1"])
    a = make(tm, {"on": "alarm", "type": "scaling_group", "group_id": "g1", "change": "add"})
    periods(tm, 90)
    evaluate(tm)
    evaluate(tm, 200)
    tm.m.actions.run_once()
    assert peers.sent == [] and results(tm, a) == [("scaling_group", "skipped", 1)]


def test_changing_actions_keeps_their_secrets(tm, hook):
    a = make(tm, {"on": "alarm", "type": "webhook", "url": hook.url})
    old = a["actions"][0]
    r = tm.patch(f"/telemetry/alarms/{a['id']}", json={"actions": [{"id": old["id"], "on": "ok", "type": "webhook", "url": hook.url},
                                                                   {"on": "alarm", "type": "webhook", "url": hook.url}]}).json()
    kept, new = r["actions"]
    assert (kept["id"], kept["on"], "secret" in kept, "secret" in new) == (old["id"], "ok", False, True)
    periods(tm, 1)
    evaluate(tm)
    tm.m.actions.run_once()
    headers, raw = hook.got[0]
    assert headers["X-CloudX-Signature"] == "sha256=" + hmac.new(old["secret"].encode(), raw, hashlib.sha256).hexdigest()
    r = tm.patch(f"/telemetry/alarms/{a['id']}", json={"actions": []}).json()
    assert r["actions"] == [] and results(tm, a) == []


@pytest.mark.parametrize("action, status", [
    ({"on": "alarm", "type": "webhook"}, 422), ({"on": "alarm", "type": "webhook", "url": "ftp://x"}, 422), ({"on": "never", "type": "webhook", "url": "http://192.0.2.1"}, 422),
    ({"on": "alarm", "type": "webhook", "url": "http://169.254.169.254/"}, 422), ({"on": "alarm", "type": "topic"}, 422), ({"on": "alarm", "type": "topic", "topic": "none"}, 404),
    ({"on": "alarm", "type": "topic", "topic": "../queues/x"}, 422), ({"on": "alarm", "type": "scaling_group", "group_id": "g1"}, 422),
    ({"on": "alarm", "type": "scaling_group", "group_id": "g2", "change": "add"}, 404), ({"on": "alarm", "type": "scaling_group", "group_id": "../g1", "change": "add"}, 422),
    ({"on": "alarm", "type": "scaling_group", "group_id": "g1", "change": "add", "amount": 0}, 422), ({"on": "alarm", "type": "topic", "topic": "news", "amount": 2}, 422),
    ({"on": "alarm", "type": "scaling_group", "group_id": "g1", "change": "remove", "amount": 101, "unit": "percent"}, 422),
    ({"on": "alarm", "type": "topic", "topic": "news", "repeat": True}, 422), ({"on": "alarm", "type": "topic", "topic": "news", "id": "of-another"}, 404),
])
def test_what_is_refused(tm, peers, action, status):
    peers.groups["g2"] = ("p2", [])
    r = tm.post("/telemetry/alarms", json={**BODY, "actions": [action]})
    assert r.status_code == status, r.text
    assert tm.get("/telemetry/alarms").json() == []


def test_at_most_five_and_a_service_that_is_away(tm, peers):
    news = {"on": "alarm", "type": "topic", "topic": "news"}
    assert tm.post("/telemetry/alarms", json={**BODY, "actions": [news] * 6}).status_code == 422
    peers.down.add("messaging")
    r = tm.post("/telemetry/alarms", json={**BODY, "actions": [news]})
    assert r.status_code == 503 and "messaging" in r.json()["detail"]


def test_old_results_are_forgotten(tm, peers):
    a = make(tm, {"on": "alarm", "type": "topic", "topic": "news"})
    periods(tm, 90)
    evaluate(tm)
    tm.m.actions.run_once()
    with tm.m.db.SessionLocal() as db:
        tm.m.actions.forget(db)
        assert len(results(tm, a)) == 1
        tm.at(8 * 86400)
        tm.m.actions.forget(db)
    assert results(tm, a) == []
