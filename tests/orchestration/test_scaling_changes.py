"""A scaling group holds the number of servers that is wanted, knows them, and keeps its pool right.

orchestration-api and orchestration-worker are the real ones; compute, the load balancer, images and networks are one stand-in.
"""
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest
import requests
from services.orchestration_worker.app import main as w
from shared import services

from tests.orchestration.test_history_internal import ADMIN, MEMBER, TOKEN, env  # noqa: F401

BODY = {"name": "web", "image_id": "i", "flavor_id": "f", "network_id": "n", "min_instances": 0, "max_instances": 5}
INTERNAL = {"X-Internal-Token": TOKEN}


class Answer:
    def __init__(self, status, body=None):
        self.status_code, self.body, self.text, self.content = status, body, str(body), b"x"
        self.ok = status < 400

    def json(self):
        if self.body is None:
            raise ValueError("not JSON")
        return self.body


class Cloud:
    def __init__(self):
        self.servers, self.pool, self.cpu = {}, [], {}
        self.known = {"/images/i", "/flavors/f", "/networks/n", "/pools/p", "/networks/n2", "/security-groups/web", "/volume-types/fast"}
        self.sent, self.fail, self.before, self.n, self.lock = [], {}, None, 0, threading.Lock()
        self.asked, self.ports, self.weights, self.zones, self.full, self.nodes = [], {}, {}, {"a", "b", "c"}, set(), 2   # what compute was asked for; zones without room

    def request(self, method, service, path, headers=None, json=None, timeout=None):
        services.by_name(service)   # a KeyError: the catalog has no such service
        self.sent.append((method, service, path, headers or {}))
        if self.before:
            self.before(method, service, path)
        if (method, service) in self.fail:
            wrong = self.fail[(method, service)]
            if isinstance(wrong, Exception):
                raise wrong
            return Answer(wrong, {"detail": "it does not work"})
        if service == "compute" and path.startswith("/servers"):
            return self._compute(method, path, json)
        if service == "load-balancer" and "/members" in path:
            if method == "POST":
                self.pool += [json["instance_id"]] if json["instance_id"] not in self.pool else []
                self.ports[json["instance_id"]] = json.get("protocol_port")
                return Answer(201, {})
            sid = path.rsplit("/", 1)[1]
            if method == "PUT":
                self.weights[sid] = json["weight"]
                return Answer(200, {}) if sid in self.pool else Answer(404)
            return Answer(204) if sid in self.pool and not self.pool.remove(sid) else Answer(404)
        if path == "/os-availability-zone":
            return Answer(200, {"availabilityZoneInfo": [{"zoneName": z} for z in sorted(self.zones)]})
        if path.startswith("/keypairs/"):   # only their owner sees them
            return Answer(200, {"id": "k1", "name": "laptop", "public_key": "ssh-ed25519 AAAA me"}) if path == "/keypairs/laptop" and "X-Caller-Claims" not in headers else Answer(404)
        return Answer(200, {"id": path.rsplit("/", 1)[1]}) if path in self.known else Answer(404)

    def _compute(self, method, path, body):
        if method == "POST":
            zone = body.get("availability_zone")
            if zone in self.full or (not zone and self.full):
                return Answer(409, {"detail": "No valid host was found"})
            self.asked.append(body)
            return Answer(201, self.make(body["name"], zone=zone))
        found = next((s for s in self.servers.values() if path.split("/")[2] in (s["id"], s["name"])), None)
        if found and method == "DELETE" and found.get("locked"):
            return Answer(409, {"detail": "server is locked; unlock it first"})
        if found and method == "DELETE":
            del self.servers[found["id"]]
        return Answer(200, found) if found else Answer(404)

    def make(self, name, project="p1", status="ACTIVE", zone=None):
        with self.lock:
            self.n += 1
            s = {"id": f"srv{self.n}", "name": name, "project_id": project, "status": status, "ip_address": f"10.0.0.{self.n}",
                 "host": f"{zone or 'node'}{self.n % self.nodes}", "locked": False}
            self.servers[s["id"]] = s
            return s


@pytest.fixture
def cloud(env, monkeypatch):  # noqa: F811
    c, s = Cloud(), env.m.scaling
    c.env, c.s, client = env, s, env.client
    client.headers["Authorization"] = "Bearer t"
    monkeypatch.setattr(s.catalog, "request", c.request)
    monkeypatch.setattr(env.m, "_limits", lambda project_id: None)
    monkeypatch.setattr(s, "run_async", lambda do, *args: do(*args))
    c.events = []
    monkeypatch.setattr(s, "publish_event", lambda kind, payload: c.events.append((kind, payload)))
    monkeypatch.setattr(s, "_listing", lambda age=10: {x["id"]: dict(x) for x in c.servers.values()})
    nodes = s.health.nodes
    monkeypatch.setattr(s.health, "nodes", lambda age: nodes(0))
    api = threading.Lock()   # sqlite

    def http(method):
        def f(url, json=None, headers=None, timeout=None):
            service, path = url.split("//")[1].split("/", 1)
            if service == "telemetry":
                sid = path.split("instance_id=")[1].split("&")[0]
                return Answer(200, [{"value": c.cpu[sid]}] if sid in c.cpu else [])
            with api:
                r = getattr(client, method)("/" + path, headers=INTERNAL, **({"json": json} if json is not None else {}))
            return Answer(r.status_code, r.json())
        return f
    for m in ("get", "post"):
        monkeypatch.setattr(w.requests, m, http(m))
    monkeypatch.setattr(w, "_peer", lambda service: f"http://{service}")

    client.delete("/scaling-groups/g1?keep_servers=true")
    c.events.clear()
    c.make_group = lambda **k: _ok(client.post("/scaling-groups", json={**BODY, "drain_seconds": 0, "replace_broken": False, **k}))   # test_scaling_health.py has those that replace
    c.set = lambda g, **k: client.patch(f"/scaling-groups/{g['id']}", json=k)
    c.scale = lambda g, n: client.post(f"/scaling-groups/{g['id']}/scale", json={"desired_instances": n})
    c.show = lambda g: client.get(f"/scaling-groups/{g['id']}").json()
    c.members = lambda g: client.get(f"/scaling-groups/{g['id']}/instances").json()
    c.history = lambda g: client.get(f"/scaling-groups/{g['id']}/history").json()
    c.do = lambda g, what: client.post(f"/scaling-groups/{g['id']}/{what}")
    c.age = lambda g, seconds: _age(env.m, g, seconds)

    def rounds(n=1):
        for _ in range(n):
            w.one_round()
    c.rounds = rounds
    return c


def _ok(r):
    assert r.status_code == 201, r.text
    return r.json()


def _age(m, g, seconds):
    """As if everything of the group had happened `seconds` earlier."""
    with m.SessionLocal() as db:
        for row in [db.get(m.ScalingGroup, g["id"]), *db.query(m.ScalingGroupInstance).filter_by(group_id=g["id"])]:
            for f in ("created_at", "last_scale_out_at", "last_scale_in_at", "retry_at", "leaves_at"):
                if getattr(row, f, None):
                    setattr(row, f, getattr(row, f) - timedelta(seconds=seconds))
        db.commit()


# ---- the minimum ----

def test_a_new_group_comes_to_its_minimum(cloud):
    g = cloud.make_group(min_instances=2)
    cloud.rounds(2)
    assert len(cloud.servers) == 2 and [m["status"] for m in cloud.members(g)] == ["active"] * 2
    assert "made with 2" in cloud.history(g)[0]["reason"] and cloud.show(g)["last_scale_out_at"] is None


def tries(cloud):
    return len([s for s in cloud.sent if s[0] == "POST" and s[1] == "compute"])


def test_a_server_that_cannot_be_made_is_tried_again_after_longer_and_longer_pauses(cloud):
    cloud.fail[("POST", "compute")] = 413
    g = cloud.make_group(min_instances=2)
    assert cloud.members(g) == [] and tries(cloud) == 1
    assert "it does not work" in cloud.show(g)["problem"] and cloud.show(g)["retry_at"]
    cloud.rounds(3)
    assert tries(cloud) == 1 and "it does not work" in cloud.show(g)["problem"]
    for n, pause in enumerate((31, 61, 121, 241, 481, 901, 901), 2):
        cloud.age(g, pause - 5)
        cloud.rounds()
        assert tries(cloud) == n - 1
        cloud.age(g, 6)
        cloud.rounds()
        assert tries(cloud) == n
    assert [kind for kind, _ in cloud.events].count("scaling_group.error") == 1   # not one for every try
    cloud.fail.clear()
    cloud.age(g, 1000)
    cloud.rounds()
    assert len(cloud.members(g)) == 2 and (cloud.show(g)["problem"], cloud.show(g)["retry_at"]) == (None, None)


def test_a_new_wish_does_not_wait_for_the_pause(cloud):
    g = cloud.make_group()
    cloud.fail[("POST", "compute")] = 413
    cloud.scale(g, 2)
    cloud.fail.clear()
    cloud.scale(g, 3)
    assert len(cloud.servers) == 3 and cloud.show(g)["problem"] is None


# ---- servers that are gone or broken ----

def test_a_server_that_somebody_deleted_is_replaced_up_to_the_minimum(cloud):
    g = cloud.make_group(min_instances=1, max_instances=2, load_balancer_pool_id="p")
    cloud.rounds()
    cloud.do(g, "scale-out")
    gone = cloud.members(g)[0]["server_id"]
    del cloud.servers[gone]
    cloud.rounds()
    assert [m["server_id"] for m in cloud.members(g)] == list(cloud.servers) == cloud.pool and len(cloud.servers) == 1
    assert [h["server_id"] for h in cloud.history(g) if h["action"] == "lost"] == [gone]
    cloud.servers.clear()
    cloud.rounds()
    assert len(cloud.members(g)) == 1 and cloud.members(g)[0]["server_id"] in cloud.servers


def test_a_server_is_not_given_up_because_a_list_does_not_have_it(cloud, monkeypatch):
    g = cloud.make_group(min_instances=1)
    cloud.rounds()
    monkeypatch.setattr(cloud.s, "_listing", lambda: {})
    cloud.rounds()
    assert len(cloud.servers) == len(cloud.members(g)) == 1
    cloud.fail[("GET", "compute")] = 503
    cloud.rounds()
    assert len(cloud.members(g)) == 1


def test_a_server_in_error_is_seen_and_goes_first(cloud):
    g = cloud.make_group()
    for _ in range(2):
        cloud.do(g, "scale-out")
    old, new = [m["server_id"] for m in cloud.members(g)]
    cloud.servers[old]["status"] = "ERROR"
    cloud.rounds()
    assert {m["server_id"]: m["status"] for m in cloud.members(g)} == {old: "error", new: "active"}
    assert cloud.do(g, "scale-in").status_code == 200 and list(cloud.servers) == [new]


def test_a_server_that_works_again_is_active_again(cloud):
    g = cloud.make_group()
    cloud.do(g, "scale-out")
    sid = "srv1"
    for status, seen in (("ERROR", "error"), ("SHUTOFF", "active")):
        cloud.servers[sid]["status"] = status
        cloud.rounds()
        assert cloud.members(g)[0]["status"] == seen


# ---- once, not once per caller ----

def warm(cloud, g):
    """Its servers have been working for a while, and nothing changed lately."""
    cloud.age(g, 2000)
    cloud.rounds()


def test_three_workers_and_one_high_cpu_make_one_server(cloud):
    g = cloud.make_group(target_cpu_percent=50, cooldown_seconds=0)
    cloud.do(g, "scale-out")
    warm(cloud, g)
    cloud.cpu["srv1"] = 90
    seen, instances = cloud.show(g), cloud.members(g)
    for _ in range(3):
        w._check_group(seen, instances)
    assert len(cloud.servers) == 2


def test_a_worker_with_an_old_view_of_the_group_keeps_to_the_cooldown(cloud):
    g = cloud.make_group(target_cpu_percent=50, cooldown_seconds=300)
    cloud.do(g, "scale-out")
    warm(cloud, g)
    cloud.cpu["srv1"] = 90
    before = cloud.show(g)
    w._check_group(before, cloud.members(g))
    cloud.cpu["srv2"] = 90
    w._check_group(before, cloud.members(g))
    assert len(cloud.servers) == 2


def alarm(cloud, g, action="scale_out"):
    return cloud.env.client.post(f"/internal/scaling-groups/{g['id']}/scale", json={"project_id": "p1", "action": action, "reason": "Alarm hot"}, headers=INTERNAL)


def test_an_alarm_changes_the_group_at_once_and_once_per_cooldown(cloud):
    g = cloud.make_group(target_cpu_percent=None, cooldown_seconds=60)
    assert [alarm(cloud, g).status_code for _ in range(2)] == [202, 409]
    assert len(cloud.servers) == 1 and cloud.history(g)[0]["reason"] == "Alarm hot"
    cloud.age(g, 61)
    assert alarm(cloud, g).status_code == 202 and len(cloud.servers) == 2


def test_an_alarm_does_not_pile_up_wishes_while_the_group_still_grows(cloud):
    g = cloud.make_group(target_cpu_percent=None, cooldown_seconds=0)
    cloud.fail[("POST", "compute")] = 500
    assert [alarm(cloud, g).status_code for _ in range(2)] == [202, 409]
    assert cloud.show(g)["desired_instances"] == 1


def test_two_users_at_once_do_not_pass_the_maximum(cloud):
    g = cloud.make_group(max_instances=1)
    inner = []

    def second(method, service, path):   # while compute makes the first server
        if method == "POST" and service == "compute" and not inner:
            inner.append(None)
            inner.append(cloud.do(g, "scale-out"))
    cloud.before = second
    assert cloud.do(g, "scale-out").status_code == 200
    assert inner[1].status_code == 400 and "max" in inner[1].json()["detail"] and len(cloud.servers) == 1


def test_the_history_counts_the_servers_that_are_there(cloud):
    g = cloud.make_group()

    def second(method, service, path):   # it is made, and there, before the first one
        if method == "POST" and service == "compute":
            cloud.before = None
            cloud.do(g, "scale-out")
    cloud.before = second
    cloud.do(g, "scale-out")
    cloud.do(g, "scale-in")
    assert [(h["instance_count_before"], h["instance_count_after"]) for h in sorted(cloud.history(g), key=lambda h: h["id"])] == [(0, 1), (1, 2), (2, 1)]


def test_the_minimum_holds_while_another_server_is_going(cloud):
    g = cloud.make_group(min_instances=1)
    cloud.do(g, "scale-out")
    inner = []

    def second(method, service, path):
        if method == "DELETE" and not inner:
            inner.append(None)
            inner.append(cloud.do(g, "scale-in"))
    cloud.before = second
    assert cloud.do(g, "scale-in").status_code == 200 and inner[1].status_code == 400 and len(cloud.servers) == 1


# ---- what is interrupted ----

def test_a_server_whose_making_was_not_answered_is_found_by_its_name(cloud):
    g = cloud.make_group()

    def late(method, service, path):
        if method == "POST" and service == "compute":
            cloud.make(cloud.members(g)[0]["server_name"])
            raise requests.ReadTimeout("60 s")
    cloud.before = late
    cloud.do(g, "scale-out")
    assert [m["status"] for m in cloud.members(g)] == ["creating"] and "did not answer" in cloud.show(g)["problem"]
    cloud.before = None
    cloud.rounds()
    assert [(m["server_id"], m["status"]) for m in cloud.members(g)] == [("srv1", "active")] and len(cloud.history(g)) == 1


def test_an_error_of_a_proxy_does_not_say_that_there_is_no_server(cloud, monkeypatch):
    g, real = cloud.make_group(), cloud.request

    def proxy(method, service, path, **k):
        r = real(method, service, path, **k)
        return Answer(504, None) if method == "POST" and service == "compute" else r   # <html>504 Gateway Time-out</html>
    monkeypatch.setattr(cloud.s.catalog, "request", proxy)
    cloud.do(g, "scale-out")
    assert len(cloud.servers) == 1 and [m["server_id"] for m in cloud.members(g)] == [""]
    cloud.rounds()
    assert [m["server_id"] for m in cloud.members(g)] == ["srv1"] and len(cloud.servers) == 1


def test_the_place_of_a_server_that_never_came_is_free_after_ten_minutes(cloud):
    g = cloud.make_group()
    cloud.fail[("POST", "compute")] = requests.ReadTimeout("60 s")
    cloud.do(g, "scale-out")
    cloud.fail.clear()
    cloud.rounds()
    assert [m["status"] for m in cloud.members(g)] == ["creating"]
    late = cloud.members(g)[0]["id"]
    cloud.age(g, 601)
    cloud.rounds()
    assert late not in [m["id"] for m in cloud.members(g)] and len(cloud.servers) == len(cloud.members(g)) == 1


def test_a_server_of_another_project_with_that_name_is_not_taken(cloud):
    g = cloud.make_group()
    cloud.fail[("POST", "compute")] = requests.ReadTimeout("60 s")
    cloud.do(g, "scale-out")
    cloud.make(cloud.members(g)[0]["server_name"], project="p2")
    cloud.rounds()
    assert cloud.members(g)[0]["status"] == "creating"


def test_a_removal_that_a_restart_stopped_is_finished(cloud):
    g = cloud.make_group(load_balancer_pool_id="p")
    cloud.do(g, "scale-out")
    with cloud.env.m.SessionLocal() as db:
        db.query(cloud.env.m.ScalingGroupInstance).filter_by(group_id=g["id"]).one().status = "deleting"
        db.get(cloud.env.m.ScalingGroup, g["id"]).desired_instances = 0
        db.commit()
    cloud.rounds()
    assert (cloud.servers, cloud.pool, cloud.members(g)) == ({}, [], [])


# ---- the pool ----

def test_scaling_by_hand_keeps_the_pool_right(cloud):
    g = cloud.make_group(load_balancer_pool_id="p")
    cloud.do(g, "scale-out")
    assert cloud.pool == ["srv1"]
    cloud.do(g, "scale-in")
    assert (cloud.pool, cloud.servers) == ([], {})
    assert [s[:2] for s in cloud.sent if s[0] == "DELETE"] == [("DELETE", "load-balancer"), ("DELETE", "compute")]


def test_a_pool_that_does_not_answer_is_asked_again(cloud):
    g = cloud.make_group(load_balancer_pool_id="p")
    cloud.fail[("POST", "load-balancer")] = 503
    cloud.do(g, "scale-out")
    assert cloud.members(g)[0]["status"] == "joining" and "does not work" in cloud.show(g)["problem"]
    cloud.fail.clear()
    cloud.rounds()
    assert cloud.pool == ["srv1"] and cloud.members(g)[0]["status"] == "active" and cloud.show(g)["problem"] is None


def test_a_server_that_goes_while_it_comes_into_the_pool_does_not_stay_there(cloud):
    g = cloud.make_group(load_balancer_pool_id="p")

    def gone(method, service, path):
        if method == "POST" and service == "load-balancer":
            cloud.before = None
            assert cloud.do(g, "scale-in").status_code == 200
    cloud.before = gone
    cloud.do(g, "scale-out")
    assert (cloud.pool, cloud.servers, cloud.members(g)) == ([], {}, [])


@pytest.mark.parametrize("service", ["load-balancer", "compute"])
def test_a_server_that_cannot_be_removed_now_goes_later(cloud, service):
    g = cloud.make_group(load_balancer_pool_id="p")
    cloud.scale(g, 2)
    cloud.fail[("DELETE", service)] = 503
    cloud.do(g, "scale-in")
    assert "it does not work" in cloud.show(g)["problem"] and sorted(m["status"] for m in cloud.members(g)) == ["active", "deleting"]
    cloud.fail.clear()
    cloud.rounds()
    assert cloud.pool == ["srv1"] == list(cloud.servers) == [m["server_id"] for m in cloud.members(g)] and cloud.show(g)["problem"] is None


def test_a_server_leaves_the_pool_some_time_before_it_is_deleted(cloud):
    g = cloud.make_group(load_balancer_pool_id="p", drain_seconds=30)
    cloud.scale(g, 2)
    cloud.do(g, "scale-in")
    assert sorted(m["status"] for m in cloud.members(g)) == ["active", "draining"] and cloud.weights == {"srv2": 0}   # it finishes its connections and gets no new ones
    cloud.rounds()
    assert len(cloud.servers) == 2 and cloud.show(g)["server_count"] == 1
    cloud.age(g, 31)
    cloud.rounds()
    assert cloud.pool == ["srv1"] == list(cloud.servers)


def test_a_group_that_shrinks_and_grows_at_once_does_not_wait_for_the_old_server(cloud):
    g = cloud.make_group(load_balancer_pool_id="p", drain_seconds=30)
    cloud.scale(g, 2)
    cloud.scale(g, 1)
    cloud.scale(g, 2)
    assert sorted(m["status"] for m in cloud.members(g)) == ["active", "active", "draining"] and cloud.show(g)["server_count"] == 2


def test_the_port_of_a_group_goes_with_its_servers(cloud):
    cloud.make_group(name="a", load_balancer_pool_id="p", min_instances=1, load_balancer_port=8080)
    cloud.make_group(name="b", load_balancer_pool_id="p", min_instances=1)
    assert cloud.ports == {"srv1": 8080, "srv2": None}   # none: that of the pool


# ---- the CPU ----

def test_a_group_does_not_shrink_while_the_cpu_of_a_server_is_unknown(cloud):
    g = cloud.make_group(target_cpu_percent=50)
    for _ in range(3):
        cloud.do(g, "scale-out")
    warm(cloud, g)
    cloud.cpu["srv1"] = 2
    cloud.rounds()
    assert len(cloud.servers) == 3
    cloud.cpu.update(srv2=2, srv3=2)
    cloud.rounds()
    assert len(cloud.servers) == 2 and "srv3" not in cloud.servers


# ---- deletion ----

def test_deleting_a_group_deletes_its_servers(cloud):
    g = cloud.make_group(load_balancer_pool_id="p")
    for _ in range(3):
        cloud.do(g, "scale-out")
    cloud.make("of somebody else")
    assert cloud.env.client.delete(f"/scaling-groups/{g['id']}").status_code == 204
    assert list(cloud.servers) == ["srv4"] and cloud.pool == [] and cloud.env.client.get(f"/scaling-groups/{g['id']}").status_code == 404


def test_deleting_a_group_can_leave_its_servers(cloud):
    g = cloud.make_group(load_balancer_pool_id="p")
    cloud.do(g, "scale-out")
    assert cloud.env.client.delete(f"/scaling-groups/{g['id']}?keep_servers=true").status_code == 204
    assert list(cloud.servers) == cloud.pool == ["srv1"] and cloud.env.client.get(f"/scaling-groups/{g['id']}").status_code == 404


def test_a_group_that_cannot_go_yet_goes_later_and_does_not_change_meanwhile(cloud):
    g = cloud.make_group(min_instances=1)
    cloud.rounds()
    cloud.fail[("DELETE", "compute")] = 503
    assert cloud.env.client.delete(f"/scaling-groups/{g['id']}").status_code == 204
    assert cloud.show(g)["status"] == "deleting"
    assert cloud.do(g, "scale-out").status_code == 409 and cloud.env.client.patch(f"/scaling-groups/{g['id']}", json={"min_instances": 0}).status_code == 409
    ask = {"project_id": "p1", "action": "scale_out", "reason": "x"}
    assert cloud.env.client.post(f"/internal/scaling-groups/{g['id']}/scale", json=ask, headers=INTERNAL).status_code == 409
    cloud.rounds()
    assert len(cloud.servers) == 1
    cloud.fail.clear()
    cloud.rounds()
    assert cloud.servers == {} and cloud.env.client.get(f"/scaling-groups/{g['id']}").status_code == 404


def test_a_server_that_comes_after_its_group_is_gone_does_not_stay(cloud):
    g = cloud.make_group()

    def gone(method, service, path):
        if method == "POST" and service == "compute":
            cloud.before = None
            cloud.env.client.delete(f"/scaling-groups/{g['id']}?keep_servers=true")
    cloud.before = gone
    cloud.do(g, "scale-out")
    assert cloud.servers == {}


def test_a_group_that_is_deleted_while_a_server_is_made_takes_it_along(cloud):
    g = cloud.make_group()

    def gone(method, service, path):
        if method == "POST" and service == "compute":
            cloud.before = None
            cloud.env.client.delete(f"/scaling-groups/{g['id']}")
    cloud.before = gone
    cloud.do(g, "scale-out")
    cloud.rounds()
    assert cloud.servers == {} and cloud.env.client.get(f"/scaling-groups/{g['id']}").status_code == 404


# ---- as whom ----

def test_whoever_asks_the_group_itself_does_it_as_a_member_of_its_project(cloud):
    g = cloud.make_group()
    for who in (MEMBER, ADMIN):
        cloud.env.as_(who)
        cloud.do(g, "scale-out")
        claims = json.loads(cloud.sent[-1][3]["X-Caller-Claims"])
        assert (claims["sub"], claims["project_id"], claims["role"]) == (f"autoscale:{g['id']}", "p1", "member")
    assert len(cloud.servers) == 2


def test_only_the_worker_may_use_the_internal_routes(cloud):
    g = cloud.make_group()
    for path, body in ((f"/internal/scaling-groups/{g['id']}/change", {"action": "scale_out", "reason": "x", "count": 0}), (f"/internal/scaling-groups/{g['id']}/tend", {})):
        assert cloud.env.client.post(path, json=body).status_code == 403
    assert cloud.servers == {}


# ---- what a group may be ----

@pytest.mark.parametrize("wrong", [{"name": ""}, {"name": "   "}, {"name": "x" * 101}, {"name": "a\nb"}, {"cooldown_seconds": -5}, {"scale_in_cooldown_seconds": -1},
                                   {"target_cpu_percent": 0}, {"target_cpu_percent": 101}, {"max_instances": 1001}, {"subnet_id": "s"}, {"launch_template_id": "lt"},
                                   {"description": "x" * 256}])
def test_values_that_make_no_sense(cloud, wrong):
    r = cloud.env.client.post("/scaling-groups", json={**BODY, **wrong})
    assert r.status_code == 422, r.text
    if not {"subnet_id", "launch_template_id", "description"} & set(wrong):
        assert cloud.env.client.patch(f"/scaling-groups/{cloud.make_group()['id']}", json=wrong).status_code == 422


@pytest.mark.parametrize("field, what", [("image_id", "image"), ("flavor_id", "flavor"), ("network_id", "network"), ("load_balancer_pool_id", "pool")])
def test_a_group_of_things_that_are_not_there(cloud, field, what):
    r = cloud.env.client.post("/scaling-groups", json={**BODY, field: "nope"})
    assert r.status_code == 400 and what in r.json()["detail"] and "nope" in r.json()["detail"]


def test_the_things_of_a_group_are_looked_up_as_the_caller_and_kept_by_id(cloud):
    cloud.known.add("/images/ubuntu")
    real = cloud.request
    cloud.s.catalog.request = lambda method, service, path, **k: Answer(200, {"id": "img-1"}) if path == "/images/ubuntu" else real(method, service, path, **k)
    r = cloud.env.client.post("/scaling-groups", json={**BODY, "image_id": "ubuntu"}, headers={"Authorization": "", "X-Auth-Token": "mine"})
    assert r.json()["image_id"] == "img-1" and cloud.sent[-1][3] == {"Authorization": "Bearer mine"}


def test_names_do_not_repeat(cloud):
    g = cloud.make_group()
    for _ in range(3):
        cloud.do(g, "scale-out")
    del cloud.servers["srv1"]
    cloud.rounds()
    cloud.do(g, "scale-out")
    names = [s["name"] for s in cloud.servers.values()]
    assert len(set(names)) == 3 and all(n.startswith("web-asg-") for n in names)


def test_a_group_with_a_long_name_from_before_can_still_grow(cloud):
    g = cloud.make_group()
    with cloud.env.m.SessionLocal() as db:
        db.get(cloud.env.m.ScalingGroup, g["id"]).name = "y" * 128
        db.commit()
    cloud.do(g, "scale-out")
    assert len(cloud.members(g)[0]["server_name"]) <= 128 and len(cloud.servers) == 1


def test_the_worker_goes_on_when_one_group_fails(cloud, monkeypatch):
    a, b = cloud.make_group(min_instances=1), cloud.make_group(name="b", min_instances=1)
    real = w._tend
    monkeypatch.setattr(w, "_tend", lambda gid: (_ for _ in ()).throw(RuntimeError("x")) if gid == a["id"] else real(gid))
    cloud.rounds()
    assert len(cloud.members(b)) == 1


# ---- the number that is wanted ----

def test_a_group_goes_to_the_number_that_is_wanted(cloud):
    g = cloud.make_group(max_instances=8)
    for n in (6, 2, 0, 3):
        r = cloud.scale(g, n)
        assert r.status_code == 200 and r.json()["desired_instances"] == n
        assert len(cloud.servers) == cloud.show(g)["server_count"] == n
    assert [p["desired_instances"] for kind, p in cloud.events if kind == "scaling_group.scale"] == [6, 2, 0, 3]
    assert cloud.events[1][1]["user_id"] == "u-member" and cloud.events[1][1]["project_id"] == "p1"


@pytest.mark.parametrize("n, status", [(6, 400), (0, 400), (-1, 422), ("x", 422)])
def test_a_number_outside_the_limits(cloud, n, status):
    g = cloud.make_group(min_instances=1)
    r = cloud.scale(g, n)
    assert r.status_code == status and cloud.show(g)["desired_instances"] == 1
    assert status == 422 or "between 1 and 5" in r.json()["detail"]


def test_a_group_starts_with_the_number_that_is_given(cloud):
    assert cloud.make_group(desired_instances=3)["desired_instances"] == 3 and len(cloud.servers) == 3
    r = cloud.env.client.post("/scaling-groups", json={**BODY, "name": "b", "desired_instances": 6})
    assert r.status_code == 422 and "desired_instances" in r.text


def test_new_limits_move_the_number(cloud):
    g = cloud.make_group()
    cloud.set(g, min_instances=2)
    assert len(cloud.servers) == 2 and "minimum" in cloud.history(g)[0]["reason"]
    cloud.set(g, min_instances=0, max_instances=1)
    assert len(cloud.servers) == 1 and "maximum" in cloud.history(g)[0]["reason"] and cloud.show(g)["desired_instances"] == 1


def test_two_changes_by_hand_at_once_both_count(cloud):
    g, inner = cloud.make_group(), []

    def second(method, service, path):
        if method == "POST" and service == "compute" and not inner:
            inner.append(cloud.do(g, "scale-out").status_code)
    cloud.before = second
    cloud.do(g, "scale-out")
    assert inner == [200] and len(cloud.servers) == 2 == cloud.show(g)["desired_instances"]


def test_only_one_works_on_a_group_and_another_goes_on_when_it_died(cloud):
    g, m = cloud.make_group(), cloud.env.m
    with m.SessionLocal() as db:
        row = db.get(m.ScalingGroup, g["id"])
        row.held_by, row.held_until = "another controller", datetime.now(timezone.utc) + timedelta(seconds=60)
        db.commit()
    assert cloud.do(g, "scale-out").json()["desired_instances"] == 1
    cloud.rounds()
    assert cloud.servers == {}
    with m.SessionLocal() as db:
        db.get(m.ScalingGroup, g["id"]).held_until = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    cloud.rounds()
    assert len(cloud.servers) == 1


def test_who_lost_the_group_stops_and_the_next_one_finds_the_server(cloud):
    g, m = cloud.make_group(), cloud.env.m

    def lost(method, service, path):
        if method == "POST" and service == "compute":
            cloud.before = None
            with m.SessionLocal() as db:
                db.get(m.ScalingGroup, g["id"]).held_by = "another controller"
                db.commit()
    cloud.before = lost
    cloud.scale(g, 3)
    assert len(cloud.servers) == 1 and [x["status"] for x in cloud.members(g)] == ["creating"]
    with m.SessionLocal() as db:
        db.get(m.ScalingGroup, g["id"]).held_until = None
        db.commit()
    cloud.rounds()
    assert len(cloud.servers) == 3 == len(cloud.members(g)) and {x["status"] for x in cloud.members(g)} == {"active"}


def test_a_low_cpu_makes_do_with_what_is_there_when_the_group_cannot_grow(cloud):
    g = cloud.make_group(target_cpu_percent=50)
    cloud.scale(g, 2)
    warm(cloud, g)
    cloud.fail[("POST", "compute")] = 413
    cloud.scale(g, 4)
    cloud.cpu.update(srv1=1, srv2=1)
    cloud.rounds()
    assert cloud.show(g)["desired_instances"] == 1 == len(cloud.servers) and cloud.show(g)["problem"] is None


# ---- the template ----

FULL = {"extra_network_ids": ["n2"], "security_groups": ["web"], "key_name": "laptop", "user_data": "#cloud-config\n", "volume_size": 9, "volume_type": "fast"}


def templates(cloud, g):
    return cloud.env.client.get(f"/scaling-groups/{g['id']}/templates").json()


def test_the_servers_are_made_from_the_template(cloud):
    cloud.make_group(min_instances=1, **FULL)
    want = {"image": "i", "flavor": "f", "network": "n", "networks": ["n2"], "security_groups": ["web"], "key_name": "laptop", "public_key": "ssh-ed25519 AAAA me",
            "user_data": "#cloud-config\n", "volume_size": 9, "volume_type": "fast"}
    assert {k: v for k, v in cloud.asked[0].items() if k in want} == want


def test_a_change_of_the_template_is_a_new_version_and_leaves_the_servers(cloud):
    g = cloud.make_group(min_instances=1, **FULL)
    cloud.known.add("/images/i2")
    changed = cloud.set(g, image_id="i2", key_name=None).json()
    assert (changed["template_version"], changed["image_id"]) == (2, "i2")
    cloud.scale(g, 2)
    assert [m["template_version"] for m in cloud.members(g)] == [1, 2] and len(cloud.servers) == 2
    assert cloud.asked[1]["image"] == "i2" and cloud.asked[1]["user_data"] == "#cloud-config\n" and "public_key" not in cloud.asked[1]
    assert [(v["version"], v["image_id"], v["key_name"]) for v in templates(cloud, g)] == [(2, "i2", None), (1, "i", "laptop")]
    assert cloud.set(g, image_id="i2").json()["template_version"] == 2   # the same again is no change
    assert cloud.set(g, max_instances=9).json()["template_version"] == 2


@pytest.mark.parametrize("field, value, what", [("extra_network_ids", ["nope"], "network"), ("security_groups", ["nope"], "security group"), ("key_name", "nope", "key pair"),
                                                ("volume_type", "nope", "volume type"), ("zones", ["nope"], "availability zone")])
def test_a_template_of_things_that_are_not_there(cloud, field, value, what):
    r = cloud.env.client.post("/scaling-groups", json={**BODY, field: value})
    assert r.status_code == 400 and what in r.json()["detail"] and "nope" in r.json()["detail"]
    assert cloud.set(cloud.make_group(), **{field: value}).status_code == 400


def test_versions_that_nobody_uses_do_not_pile_up(cloud):
    g = cloud.make_group(min_instances=1)
    for n in range(30):
        cloud.set(g, volume_size=n + 1)
    kept = [v["version"] for v in templates(cloud, g)]
    assert kept[0] == 31 and kept[-1] == 1 and len(kept) == 21   # that of the server, and the newest twenty


# ---- the spread ----

def test_each_server_is_asked_to_be_apart_from_the_others(cloud):
    cloud.make_group(min_instances=3)
    assert [sorted(b["apart_from"]) for b in cloud.asked] == [[], ["srv1"], ["srv1", "srv2"]]


def test_the_servers_are_shared_out_over_the_zones(cloud):
    g = cloud.make_group(min_instances=5, zones=["a", "b"])
    assert sorted(b["availability_zone"] for b in cloud.asked) == ["a", "a", "a", "b", "b"]
    cloud.scale(g, 5)
    cloud.set(g, min_instances=0)
    cloud.scale(g, 2)
    assert sorted(m["zone"] for m in cloud.members(g)) == ["a", "b"]


def test_a_full_zone_does_not_stop_the_group(cloud):
    cloud.full.add("a")
    g = cloud.make_group(min_instances=2, zones=["a", "b"])
    assert [m["zone"] for m in cloud.members(g)] == ["b", "b"] and cloud.show(g)["problem"] is None
    cloud.full.add("b")
    cloud.scale(g, 3)
    assert "No valid host" in cloud.show(g)["problem"] and len(cloud.members(g)) == 2


def test_the_fullest_node_gives_a_server_first(cloud):
    g = cloud.make_group(min_instances=3)
    for sid, host in (("srv1", "x"), ("srv2", "x"), ("srv3", "y")):
        cloud.servers[sid]["host"] = host
    cloud.set(g, min_instances=0)
    cloud.scale(g, 2)
    assert sorted(cloud.servers) == ["srv1", "srv3"]
    cloud.scale(g, 1)
    assert list(cloud.servers) == ["srv1"]   # as many on each: the newest


def test_a_locked_server_is_passed_over(cloud):
    g = cloud.make_group()
    cloud.scale(g, 3)
    cloud.servers["srv3"]["locked"] = True
    cloud.scale(g, 1)
    assert list(cloud.servers) == ["srv3"]
    cloud.scale(g, 0)
    assert list(cloud.servers) == ["srv3"] and "locked" in cloud.show(g)["problem"] and cloud.members(g)[0]["status"] == "active"
    cloud.servers["srv3"]["locked"] = False
    cloud.rounds()
    assert cloud.servers == {}


# ---- names, quota, events ----

def test_a_group_goes_by_its_name_too(cloud):
    g = cloud.make_group()
    assert cloud.env.client.post("/scaling-groups/web/scale", json={"desired_instances": 1}).status_code == 200
    assert cloud.env.client.get("/scaling-groups/web/instances").json()[0]["group_id"] == g["id"]
    r = cloud.env.client.post("/scaling-groups", json=BODY)
    assert r.status_code == 409 and "web" in r.json()["detail"]
    cloud.env.as_({**MEMBER, "project_id": "p2"})
    assert cloud.env.client.get("/scaling-groups/web").status_code == 404 and cloud.env.client.get(f"/scaling-groups/{g['id']}").status_code == 404


def test_two_groups_of_one_name_from_before_need_their_ids(cloud):
    a, b, m = cloud.make_group(), cloud.make_group(name="b"), cloud.env.m
    with m.SessionLocal() as db:
        db.get(m.ScalingGroup, b["id"]).name = "web"
        db.commit()
    r = cloud.env.client.get("/scaling-groups/web")
    assert r.status_code == 409 and "id" in r.json()["detail"] and cloud.env.client.get(f"/scaling-groups/{a['id']}").status_code == 200


def test_the_quota_of_groups(cloud, monkeypatch):
    monkeypatch.setattr(cloud.env.m, "_limits", lambda project_id: {"max_scaling_groups": 1})
    cloud.make_group()
    r = cloud.env.client.post("/scaling-groups", json={**BODY, "name": "b"})
    assert r.status_code == 413 and "max_scaling_groups is 1" in r.json()["detail"]
    monkeypatch.setattr(cloud.env.m, "_limits", lambda project_id: {"max_scaling_groups": 9, "domain": {"domain_id": "d", "project_ids": ["p1"], "caps": {"max_scaling_groups": 1}}})
    assert cloud.env.client.post("/scaling-groups", json={**BODY, "name": "b"}).status_code == 413


def test_the_events_of_a_group(cloud):
    g = cloud.make_group()
    cloud.set(g, max_instances=4)
    cloud.scale(g, 1)
    cloud.env.client.delete(f"/scaling-groups/{g['id']}")
    assert [kind for kind, _ in cloud.events] == ["scaling_group.create", "scaling_group.update", "scaling_group.scale", "scaling_group.delete"]
    assert all(p["scaling_group_id"] == g["id"] and p["project_id"] == "p1" and p["name"] == "web" for _, p in cloud.events)
    assert "user_data" not in json.dumps(cloud.events)


# ---- a worker from before, while the controllers are upgraded ----

def test_what_an_old_worker_did_is_what_is_wanted(cloud):
    g = cloud.make_group()
    cloud.make("by the old worker")
    body = {"action": "scale_out", "reason": "cpu", "server_id": "srv1", "server_name": "by the old worker", "instance_count_before": 0, "instance_count_after": 1}
    assert cloud.env.client.post(f"/scaling-groups/{g['id']}/history", json=body, headers=INTERNAL).status_code == 201
    cloud.rounds()
    assert list(cloud.servers) == ["srv1"] and cloud.show(g)["desired_instances"] == 1


def test_a_server_that_is_being_deleted_counts_no_more(cloud):
    """Who deletes a server and then asks for two has two in the end, not one."""
    g = cloud.make_group(min_instances=4, load_balancer_pool_id="p")
    cloud.set(g, min_instances=0)
    gone = cloud.members(g)[0]["server_id"]
    cloud.servers[gone]["status"] = "DELETING"
    cloud.scale(g, 2)
    del cloud.servers[gone]
    cloud.rounds(2)
    assert len(cloud.members(g)) == cloud.show(g)["desired_instances"] == 2 and gone not in cloud.pool


def test_a_change_looks_at_the_servers_as_they_are_now(cloud, monkeypatch):
    """The list of the upkeep can be ten seconds old."""
    ages = []
    monkeypatch.setattr(cloud.s, "_listing", lambda age=10: ages.append(age) or {x["id"]: dict(x) for x in cloud.servers.values()})
    g = cloud.make_group(min_instances=1)
    assert set(ages) == {0}
    ages.clear()
    cloud.rounds()
    assert ages == [10] and len(cloud.members(g)) == 1


# ---- during an upgrade ----

@pytest.mark.parametrize("how, servers", [("rounds", 3), ("scale-out", 4), ("change", 3)])
def test_a_group_that_an_orchestration_api_from_before_2_0_made(cloud, how, servers):
    """It knows neither the wanted number nor the templates; the servers of its group must not go for that."""
    m = cloud.env.m
    with m.SessionLocal() as db:
        db.add(m.ScalingGroup(id="old", project_id="p1", name="old", min_instances=1, max_instances=5, target_cpu_percent=None, launch_template_id="default", image_id="i", flavor_id="f", network_id="n"))
        for n in range(3):
            db.add(m.ScalingGroupInstance(group_id="old", server_id=cloud.make(f"old-{n}")["id"], server_name=f"old-{n}"))
        db.commit()
    g = {"id": "old"}
    if how == "scale-out":
        assert cloud.do(g, "scale-out").status_code == 200
    if how == "change":
        assert cloud.set(g, image_id="i", user_data="x").status_code == 200
    cloud.rounds(2)
    assert len(cloud.servers) == servers == cloud.show(g)["desired_instances"]
    assert [t["image_id"] for t in cloud.env.client.get("/scaling-groups/old/templates").json()] == ["i"] * (2 if how == "change" else 1)
