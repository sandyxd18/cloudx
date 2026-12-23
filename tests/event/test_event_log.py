"""The event log: every event once, with the right owner and resource, found by filter, and gone after a while."""
import json

import pytest
from sqlalchemy.exc import OperationalError

ADMIN = {"sub": "root", "project_id": "adm", "role": "admin"}


# ── what comes from the bus ───────────────────────────────────────────────────

def test_an_event_that_is_delivered_again_is_stored_once(ev):
    at = ev.ago(minutes=1)
    ev.bus(id="e1", at=at)
    ev.bus(id="e1", at=at)
    ev.bus(id="e2", at=at)
    ev.bus(at=at)      # a service of 1.0 sends no id
    ev.bus(at=at)
    assert len(ev.logs()) == 3


def test_a_message_that_is_delivered_again_makes_no_second_webhook_delivery(ev, monkeypatch):
    monkeypatch.setattr(ev.m, "check_url", lambda url, allow: url)
    ev.post("/events/subscriptions", json={"name": "n", "endpoint_url": "https://x.example/", "event_types": ["*"]})
    ev.bus(id="e1")
    ev.bus(id="e1")
    assert len(ev.get("/events/deliveries").json()) == 1


def test_a_database_that_is_away_keeps_the_event_in_the_queue_and_a_broken_event_does_not(ev, monkeypatch):
    def away(*a, **kw):
        raise OperationalError("INSERT", {}, Exception("connection refused"))
    with monkeypatch.context() as mp:
        mp.setattr(ev.m, "persist_event", away)
        with pytest.raises(OperationalError):
            ev.bus()
    ev.m._on_bus_event({"payload": {}}, b"{}")            # no type
    ev.m._on_bus_event([1], b"[1]")
    ev.m._on_bus_event({"type": "volume.update", "payload": "text", "timestamp": "soon"}, b"x")
    ev.who = ADMIN
    assert [e["event_type"] for e in ev.logs()] == ["volume.update"]


@pytest.mark.parametrize("type,payload,resource", [
    ("compute.instance.create.end", {"server_id": "s1"}, ("server", "s1")),
    ("server.update", {"server_id": "s1"}, ("server", "s1")),
    ("volume.attach", {"volume_id": "v1", "server_id": "s1"}, ("volume", "v1")),
    ("backup.update", {"backup_id": "b1", "volume_id": "v1"}, ("backup", "b1")),
    ("network.floating_ip.associate", {"floating_ip_id": "f1", "server_id": "s1"}, ("floating_ip", "f1")),
    ("network.router.create", {"router_id": "r1"}, ("router", "r1")),
    ("network.create.end", {"network_id": "n1"}, ("network", "n1")),
    ("port.create.end", {"port_id": "o1", "network_id": "n1"}, ("port", "o1")),
    ("image.upload.end", {"image_id": "i1"}, ("image", "i1")),
    ("load_balancer.delete", {"id": "l1"}, ("load_balancer", "l1")),
    ("telemetry.alarm.state_changed", {"alarm_id": "a1", "instance_id": "s1"}, ("alarm", "a1")),
    ("someone.elses.event", {"id": "x1"}, ("someone", "x1")),
])
def test_the_resource_of_an_event(ev, type, payload, resource):
    msg = {"type": type, "payload": {"project_id": "p1", **payload}, "timestamp": 0}
    ev.m._on_bus_event(msg, json.dumps(msg).encode())
    e, = ev.logs()
    assert (e["resource_type"], e["resource_id"]) == resource


def test_the_owner_the_actor_the_time_and_the_payload(ev):
    at = ev.ago(hours=2)
    ev.bus(at=at, user_id="root", actor_project_id="adm", size_gb=3)
    e, = ev.logs()
    assert (e["project_id"], e["user_id"], e["actor_project_id"], e["source"]) == ("p1", "root", "adm", "system")
    assert e["payload"]["size_gb"] == 3                      # an object, not text
    assert e["timestamp"].startswith(at.strftime("%Y-%m-%dT%H:%M:%S"))
    assert ev.get(f"/events/logs/{e['id']}").json() == e


def test_an_event_of_the_future_gets_the_time_of_now(ev):
    ev.bus(at=ev.ago(days=-400))
    assert ev.logs()[0]["timestamp"] < ev.ago(minutes=-1).isoformat()


# ── who sees what ─────────────────────────────────────────────────────────────

def test_a_project_sees_its_own_events_only(ev):
    ev.bus(project_id="p1")
    ev.bus(project_id="p2")
    ev.bus(project_id=None)
    assert [e["project_id"] for e in ev.logs()] == ["p1"]
    assert ev.logs(project_id="p2") == []
    ev.who = ADMIN
    ids = {e["project_id"]: e["id"] for e in ev.logs()}
    assert set(ids) == {"p1", "p2", None}
    assert [e["project_id"] for e in ev.logs(project_id="p2")] == ["p2"]
    ev.who = {"sub": "u1", "project_id": "p1", "role": "member"}
    assert [ev.get(f"/events/logs/{ids[p]}").status_code for p in ("p1", "p2", None)] == [200, 404, 404]


def test_a_domain_admin_can_ask_for_one_project_of_the_domain(ev, monkeypatch):
    monkeypatch.setattr("shared.domain.domain_projects", lambda d: ["p1", "p2"])
    for p in ("p1", "p2", "p3"):
        ev.bus(project_id=p)
    ev.who = {"sub": "d", "project_id": "p1", "role": "member", "domain_admin": True, "domain_id": "d1"}
    assert {e["project_id"] for e in ev.logs()} == {"p1", "p2"}
    assert {e["project_id"] for e in ev.logs(project_id="p2")} == {"p2"}
    assert ev.logs(project_id="p3") == []


# ── filters ───────────────────────────────────────────────────────────────────

def test_filters(ev):
    ev.bus("volume.create.end", at=ev.ago(hours=3), user_id="u1")
    ev.bus("volume.delete.end", at=ev.ago(hours=2), volume_id="v2")
    ev.bus("compute.instance.create.end", at=ev.ago(hours=1), server_id="s1")
    ev.bus("compute.instanceXcreate", at=ev.ago(minutes=30), id="x")
    ev.post("/events/emit", json={"event_type": "app.deployed"})
    kinds = lambda *pairs, **q: [e["event_type"] for e in ev.logs(*pairs, **q)]  # noqa: E731
    assert kinds(event_type="volume.*") == ["volume.delete.end", "volume.create.end"]
    assert kinds(("event_type", "compute.instance.*"), ("event_type", "volume.delete.end")) == ["compute.instance.create.end", "volume.delete.end"]
    assert kinds(event_type="volume.create.end,app.deployed") == ["app.deployed", "volume.create.end"]
    assert len(kinds(event_type="*")) == 5
    assert kinds(resource_type="server") == ["compute.instance.create.end"]
    assert kinds(resource_id="v2") == ["volume.delete.end"]
    assert kinds(user_id="u1") == ["app.deployed", "volume.create.end"]
    assert kinds(source="user") == ["app.deployed"]
    assert kinds(since=ev.ago(minutes=150).isoformat(), until=ev.ago(minutes=50).isoformat()) == ["compute.instance.create.end", "volume.delete.end"]
    for bad in ({"event_type": "vol*me"}, {"source": "other"}, {"event_type": "a%"}, {"limit": 0}, {"since": "soon"}):
        assert ev.get("/events/logs", params=bad).status_code == 422, bad


def test_pages_by_marker_do_not_shift_when_events_arrive(ev):
    same = ev.ago(hours=1)
    for i in range(5):
        ev.bus("volume.update", id=f"e{i}", at=same if i else ev.ago(minutes=5), n=i)   # the first has the newest time
    seen, marker = [], None
    while page := ev.logs(limit=2, **({"marker": marker} if marker else {})):
        seen += [e["payload"]["n"] for e in page]
        marker = page[-1]["id"]
        ev.bus("volume.update", n=99)
    assert seen == [0, 4, 3, 2, 1]
    assert ev.get("/events/logs", params={"marker": 12345}).status_code == 400
    ev.bus(project_id="p2", id="other")
    ev.who = ADMIN
    other = ev.logs(project_id="p2")[0]["id"]
    ev.who = {"sub": "u1", "project_id": "p1", "role": "member"}
    assert ev.get("/events/logs", params={"marker": other}).status_code == 400


# ── events of users ───────────────────────────────────────────────────────────

def test_a_user_event_belongs_to_the_caller_and_is_marked(ev):
    r = ev.post("/events/emit", json={"event_type": "app.deployed", "resource_type": "app", "resource_id": "a", "project_id": "p2",
                                      "user_id": "someone", "payload": {"v": 2}, "source": "system"})
    assert r.status_code == 201
    e = r.json()
    assert (e["project_id"], e["user_id"], e["source"], e["payload"]) == ("p1", "u1", "user", {"v": 2})
    ev.who = ADMIN
    e = ev.post("/events/emit", json={"event_type": "app.deployed", "project_id": "p2", "user_id": "u7", "payload": "text"}).json()
    assert (e["project_id"], e["actor_project_id"], e["user_id"], e["source"], e["payload"]) == ("p2", "adm", "u7", "user", "text")
    assert ev.post("/events/deliver", json={"event_type": "app.deployed"}).status_code == 202


@pytest.mark.parametrize("who", [None, ADMIN])
def test_a_user_cannot_send_the_events_of_the_services(ev, who):
    ev.who = who or ev.who
    for path in ("/events/emit", "/events/deliver"):
        for name in ("volume.delete.end", "compute.instance.delete.end", "network.router.delete"):
            assert ev.post(path, json={"event_type": name}).status_code == 422
    for bad in ({"event_type": ""}, {"event_type": "x" * 65}, {"event_type": "a b"}, {"event_type": "volume.*"},
                {"event_type": "a", "resource_type": "x" * 33}, {"event_type": "a", "resource_id": "x" * 65},
                {"event_type": "a", "payload": "x\x00"}, {"event_type": "a", "resource_id": "\x00"}):
        assert ev.post("/events/emit", json=bad).status_code == 422, bad
    assert ev.logs() == []


def test_a_token_without_a_project_sends_no_event(ev):
    ev.who = {"sub": "d", "role": "member", "domain_admin": True, "domain_id": "d1"}
    assert ev.post("/events/emit", json={"event_type": "a"}).status_code == 400


def test_the_size_and_the_number_of_user_events_are_limited(ev, monkeypatch):
    assert ev.post("/events/emit", json={"event_type": "a", "payload": {"t": "x" * 65536}}).status_code == 413
    assert ev.post("/events/emit", json={"event_type": "a", "payload": "é" * 33000}).status_code == 413
    assert ev.post("/events/emit", json={"event_type": "a", "payload": {"t": "x" * 65000}}).status_code == 201
    monkeypatch.setattr(ev.m, "EMIT_PER_HOUR", 3)
    for _ in range(5):
        ev.bus()                                              # those of the services do not count
    assert [ev.post("/events/emit", json={"event_type": "a"}).status_code for _ in range(3)] == [201, 201, 429]
    ev.who = {"sub": "u2", "project_id": "p2", "role": "member"}
    assert ev.post("/events/emit", json={"event_type": "a"}).status_code == 201


# ── types, policy, retention ──────────────────────────────────────────────────

def test_the_types_are_those_that_the_services_send(ev):
    from shared import events
    types = {t["event_type"]: t for t in ev.get("/events/types").json()["event_types"]}
    assert set(types) == set(events.TYPES)
    assert types["volume.attach"]["resource_type"] == "volume" and types["volume.attach"]["description"]


def test_every_route_has_an_action(ev):
    from tests.gates import route_actions
    actions = route_actions(ev.m.app)
    assert actions[("GET", "/events/logs")] == "event:log:list"
    assert actions[("POST", "/events/emit")] == actions[("POST", "/events/deliver")] == "event:log:emit"
    assert set(actions.values()) == {"event:log:list", "event:log:show", "event:log:emit", "event:subscription:create",
                                     "event:subscription:list", "event:subscription:show", "event:subscription:update", "event:subscription:delete",
                                     "event:delivery:list", "event:delivery:retry"}


def test_old_events_go_with_their_deliveries(ev, monkeypatch):
    monkeypatch.setattr(ev.m, "check_url", lambda url, allow: url)
    ev.post("/events/subscriptions", json={"name": "n", "endpoint_url": "https://x.example/", "event_types": ["*"]})
    for days in (200, 91, 89, 0):
        ev.bus(at=ev.ago(days=days), n=days)
    monkeypatch.setattr(ev.m, "BATCH", 1)
    monkeypatch.setattr(ev.m, "RETENTION_DAYS", 0)
    ev.m.sweep_once()
    assert len(ev.logs()) == 4
    monkeypatch.setattr(ev.m, "RETENTION_DAYS", 90)
    ev.m.sweep_once()
    assert [e["payload"]["n"] for e in ev.logs()] == [0, 89]
    assert len(ev.get("/events/deliveries").json()) == 2
