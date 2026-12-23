"""Webhooks of events: who gets which event, signing, retries, limits, and what several senders do."""
import hashlib
import hmac
import json
import time

import pytest

ADMIN = {"sub": "root", "project_id": "adm", "role": "admin"}
MEMBER = {"sub": "u1", "project_id": "p1", "role": "member"}


def deliveries(ev, **q):
    return ev.get("/events/deliveries", params=q).json()


# ── the request ───────────────────────────────────────────────────────────────

def test_an_event_is_posted_and_signed(ev, hook):
    sub = hook.subscribe(secret="a secret")
    at = ev.ago(minutes=3)
    ev.bus("volume.attach", at=at, server_id="s1", text="é")
    assert hook.got == []
    hook.run()
    (path, headers, raw), = hook.got
    said, (d,), (e,) = json.loads(raw), deliveries(ev), ev.logs()
    assert path == "/in" and headers["Content-Type"] == "application/json"
    assert said["payload"] == {"volume_id": "v1", "project_id": "p1", "server_id": "s1", "text": "é"}
    assert (said["event_type"], said["event_id"], said["log_id"]) == ("volume.attach", str(d["id"]), e["id"])
    assert (said["project_id"], said["resource_type"], said["resource_id"]) == ("p1", "volume", "v1")
    assert said["occurred_at"].startswith(at.strftime("%Y-%m-%dT%H:%M:%S")) and said["timestamp"] > said["occurred_at"]
    assert (headers["X-CloudX-Event-ID"], headers["X-CloudX-Event-Type"]) == (str(d["id"]), "volume.attach")
    # a receiver may sign the bytes it got, or write the JSON again as the docs of 1.0 said: both are the same
    again = json.dumps(said, sort_keys=True, separators=(",", ":")).encode()
    assert again == raw
    assert headers["X-CloudX-Signature"] == "sha256=" + hmac.new(b"a secret", raw, hashlib.sha256).hexdigest()
    assert (d["status"], d["attempts"], d["response_code"], d["last_error"], d["subscription_id"]) == ("success", 1, 200, None, sub["id"])
    hook.run()
    assert len(hook.got) == 1


def test_a_subscription_of_before_without_a_secret_is_not_signed(ev, hook):
    hook.subscribe()
    with ev.m.SessionLocal() as db:
        db.query(ev.m.WebhookSubscription).update({"secret": None})
        db.commit()
    ev.bus()
    hook.run()
    assert "X-CloudX-Signature" not in hook.got[0][1]


def test_text_that_a_user_event_of_before_holds_is_sent_as_text(ev, hook):
    hook.subscribe()
    ev.bus()
    with ev.m.SessionLocal() as db:
        db.query(ev.m.EventLog).update({"payload": "not json"})
        db.commit()
    hook.run()
    assert hook.said()[0]["payload"] == "not json"


def test_a_redirect_is_not_followed_and_a_private_address_is_not_called(ev, hook, monkeypatch):
    hook.subscribe()
    hook.status = 302
    ev.bus()
    hook.run()
    assert [p for p, _, _ in hook.got] == ["/in"] and "redirect" in deliveries(ev)[0]["last_error"]
    monkeypatch.setenv("OUTBOUND_ALLOWED_NETWORKS", "")
    ev.at(20)
    hook.run()
    d, = deliveries(ev)
    assert len(hook.got) == 1 and "non-public" in d["last_error"] and (d["attempts"], d["response_code"]) == (2, None)
    monkeypatch.setattr(ev.w, "ALLOW_PRIVATE", True)
    ev.at(100)
    hook.run()
    assert len(hook.got) == 2


def test_five_attempts_then_it_failed_and_it_can_be_sent_again(ev, hook):
    hook.subscribe()
    hook.status = 500
    ev.bus()
    t = 0
    for i, wait in enumerate(ev.w.WAITS, 1):
        hook.run()
        d, = deliveries(ev)
        assert (d["status"], d["attempts"], d["last_error"]) == ("pending", i, "HTTP 500") and d["next_retry_at"]
        ev.at(t + wait - 5)
        hook.run()
        assert len(hook.got) == i
        t += wait + 5
        ev.at(t)
    hook.run()
    d, = deliveries(ev)
    assert (d["status"], d["attempts"], d["next_retry_at"]) == ("failed", 5, None)
    assert {m["event_id"] for m in hook.said()} == {str(d["id"])}   # the same id every time
    hook.status = 204
    assert ev.post(f"/events/deliveries/{d['id']}/retry").json()["status"] == "pending"
    hook.run()
    assert (deliveries(ev)[0]["status"], deliveries(ev)[0]["attempts"]) == ("success", 1)


# ── who gets what ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("types,gets", [
    (["*"], 3), (["volume.*"], 2), (["volume.update"], 1), (["volume.update", "server.update"], 2), (["volume"], 0), (["compute.*"], 0)])
def test_the_types_of_a_subscription(ev, hook, types, gets):
    hook.subscribe(event_types=types)
    for t in ("volume.update", "volume.delete.end", "server.update"):
        ev.bus(t)
    hook.run()
    assert len(hook.got) == gets


def test_a_project_gets_its_own_events(ev, hook):
    hook.subscribe()
    for p in ("p1", "p2", None):
        ev.bus(project_id=p)
    hook.run()
    assert [m["project_id"] for m in hook.said()] == ["p1"]


def test_a_subscription_of_the_whole_cloud(ev, hook):
    assert "admin" in hook.subscribe(403, all_projects=True)["detail"]
    ev.who = ADMIN
    sub = hook.subscribe(all_projects=True)
    assert sub["all_projects"] is True
    for p in ("p1", "p2", None):
        ev.bus(project_id=p)
    hook.run()
    assert sorted(str(m["project_id"]) for m in hook.said()) == ["None", "p1", "p2"]
    assert [s["id"] for s in ev.get("/events/subscriptions").json()] == [sub["id"]]
    # a member of the project the admin worked in sees nothing of it
    ev.who = {**MEMBER, "project_id": "adm"}
    path = f"/events/subscriptions/{sub['id']}"
    assert ev.get("/events/subscriptions").json() == [] and deliveries(ev) == []
    assert {ev.get(path).status_code, ev.patch(path, json={"is_active": False}).status_code, ev.delete(path).status_code} == {404}
    ev.who = ADMIN
    d = deliveries(ev)[0]["id"]
    ev.who = {**MEMBER, "project_id": "adm"}
    assert ev.post(f"/events/deliveries/{d}/retry").status_code == 404


def test_another_project_cannot_touch_it(ev, hook):
    sub = hook.subscribe()
    ev.bus()
    path = f"/events/subscriptions/{sub['id']}"
    ev.who = {**MEMBER, "project_id": "p2"}
    assert [ev.get(path).status_code, ev.patch(path, json={"name": "x"}).status_code, ev.delete(path).status_code] == [404] * 3
    assert ev.get("/events/subscriptions", params={"project_id": "p1"}).json() == [] and deliveries(ev) == []
    ev.who = ADMIN
    assert [s["id"] for s in ev.get("/events/subscriptions", params={"project_id": "p1"}).json()] == [sub["id"]]


# ── managing them ─────────────────────────────────────────────────────────────

def test_the_secret_is_made_and_shown_once(ev, hook):
    sub = hook.subscribe()
    path = f"/events/subscriptions/{sub['id']}"
    assert len(sub["secret"]) >= 32 and sub["has_secret"] is True
    for r in (ev.get(path), ev.get("/events/subscriptions"), ev.patch(path, json={"name": "m"})):
        assert r.status_code == 200 and sub["secret"] not in r.text
    new = ev.patch(path, json={"secret": None}).json()["secret"]     # make a new one
    assert len(new) >= 32 and new != sub["secret"]
    ev.bus()
    hook.run()
    assert hook.got[0][1]["X-CloudX-Signature"] == "sha256=" + hmac.new(new.encode(), hook.got[0][2], hashlib.sha256).hexdigest()
    assert ev.patch(path, json={"secret": "mine"}).json().get("secret") is None


def test_changing_a_subscription(ev, hook):
    sub = hook.subscribe(event_types=["volume.*", "volume.*"])
    path = f"/events/subscriptions/{sub['id']}"
    assert sub["event_types"] == ["volume.*"]
    r = ev.patch(path, json={"name": "m", "endpoint_url": hook.url + "/new", "event_types": ["server.update"]}).json()
    assert (r["name"], r["endpoint_url"], r["event_types"], r["is_active"]) == ("m", hook.url + "/new", ["server.update"], True)
    ev.bus("server.update")
    ev.bus("volume.update")
    assert ev.patch(path, json={"is_active": False}).json()["is_active"] is False
    ev.bus("server.update")
    hook.run()
    assert hook.got == []                      # what waits is kept, what comes meanwhile is not
    ev.patch(path, json={"is_active": True})
    hook.run()
    assert [p for p, _, _ in hook.got] == ["/new"]


@pytest.mark.parametrize("bad", [
    {"endpoint_url": "ftp://8.8.8.8/"}, {"endpoint_url": "http://10.0.0.1/"}, {"endpoint_url": "https://8.8.8.8/" + "x" * 512}, {"endpoint_url": None},
    {"event_types": []}, {"event_types": ["a b"]}, {"event_types": ["vol*me"]}, {"event_types": ["a,b"]}, {"event_types": ["x" * 66]},
    {"event_types": ["a"] * 101}, {"name": ""}, {"name": "x" * 129}, {"name": None}, {"secret": ""}, {"secret": "x" * 129}, {"is_active": None}])
def test_what_is_refused(ev, hook, bad):
    path = f"/events/subscriptions/{hook.subscribe()['id']}"
    assert ev.patch(path, json=bad).status_code == 422
    if None not in bad.values():
        hook.subscribe(422, **bad)


def test_fifty_subscriptions_per_project(ev, hook, monkeypatch):
    monkeypatch.setattr(ev.m, "MAX_SUBSCRIPTIONS", 2)
    hook.subscribe()
    hook.subscribe()
    assert "2" in hook.subscribe(413)["detail"]
    ev.who = {**MEMBER, "project_id": "p2"}
    hook.subscribe()


def test_deleting_a_subscription_stops_it(ev, hook):
    sub = hook.subscribe()
    ev.bus()
    ev.bus()
    job, = ev.w.pick(5)
    assert ev.delete(f"/events/subscriptions/{sub['id']}").status_code == 204
    ev.w.finish(job, 200, None)
    hook.run()
    assert hook.got == [] and deliveries(ev) == [] and len(ev.logs()) == 2


# ── several senders ───────────────────────────────────────────────────────────

def test_a_delivery_is_with_one_sender_and_is_taken_over_when_that_one_is_gone(ev, hook):
    hook.subscribe()
    ev.bus()
    job, = ev.w.pick(5)
    assert ev.w.pick(5) == []
    d, = deliveries(ev)
    assert ev.post(f"/events/deliveries/{d['id']}/retry").status_code == 409      # it is on its way
    ev.at(ev.w.LEASE + 1)
    second, = ev.w.pick(5)
    ev.w.finish(second, 200, None)
    ev.w.finish(job, 500, "HTTP 500")                                            # too late: it has no say any more
    d, = deliveries(ev)
    assert (d["status"], d["attempts"]) == ("success", 1)


def test_one_subscription_or_project_does_not_take_all_the_room(ev, hook):
    for p in ("p1", "p2"):
        ev.who = {**MEMBER, "project_id": p}
        for _ in range(5):
            hook.subscribe()
        for _ in range(4):
            ev.bus(project_id=p)
    jobs = []
    while more := ev.w.pick(100):
        jobs += more
    projects = [json.loads(ev.w.body_of(j))["project_id"] for j in jobs]
    subs = [j.subscription_id for j in jobs]
    assert {p: projects.count(p) for p in ("p1", "p2")} == {"p1": 8, "p2": 8}
    assert max(subs.count(s) for s in subs) == 2


def test_the_event_worker_of_before_gets_nothing_to_send(ev, hook):
    """During an upgrade it may still run; it asks with the internal token."""
    from shared.auth_middleware import require_user_or_internal
    hook.subscribe()
    ev.bus()
    ev.m.app.dependency_overrides[require_user_or_internal] = lambda: {"sub": "internal", "project_id": "admin", "role": "admin", "scope_type": "system"}
    assert deliveries(ev, status="pending") == [] and len(deliveries(ev)) == 1


def test_deliveries_by_filter_and_marker(ev, hook):
    a, b = hook.subscribe(), hook.subscribe(event_types=["volume.delete"])
    for _ in range(3):
        ev.bus()
    hook.run()
    ev.bus("volume.delete")
    assert len(deliveries(ev, subscription_id=a["id"])) == 4 and len(deliveries(ev, subscription_id=b["id"])) == 1
    assert len(deliveries(ev, status="success")) == 3 and len(deliveries(ev, status="pending")) == 2
    assert ev.get("/events/deliveries", params={"status": "nope"}).status_code == 422
    first = deliveries(ev, limit=2)
    rest = deliveries(ev, limit=10, marker=first[-1]["id"])
    assert [d["id"] for d in first + rest] == [d["id"] for d in deliveries(ev)] and len(rest) == 3


def test_deliveries_go_after_seven_days_and_the_events_stay(ev, hook, monkeypatch):
    hook.subscribe()
    ev.bus()
    hook.run()
    ev.bus()
    monkeypatch.setattr(ev.m, "RETENTION_DAYS", 0)
    ev.m.sweep_once()
    assert len(deliveries(ev)) == 2
    ev.at(7 * 86400 + 60)
    ev.m.sweep_once()
    assert deliveries(ev) == [] and len(ev.logs()) == 2


def test_an_event_is_not_lost_when_storing_it_breaks_a_rule_of_the_database(ev, hook, monkeypatch):
    """Only an event that is there already may be passed over."""
    from sqlalchemy.exc import IntegrityError

    def gone(*a, **kw):
        raise IntegrityError("INSERT", {}, Exception("foreign key"))
    monkeypatch.setattr(ev.m, "persist_event", gone)
    with pytest.raises(IntegrityError):
        ev.bus(id="e1")


def test_the_threads_send_without_being_asked(ev, hook):
    hook.subscribe()
    stop = ev.w.start()
    try:
        for _ in range(10):
            ev.bus()
        until = time.monotonic() + 10
        while len(hook.got) < 10 and time.monotonic() < until:
            time.sleep(0.02)
        assert len({m["event_id"] for m in hook.said()}) == len(hook.got) == 10
    finally:
        stop()
