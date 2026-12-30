"""A scaling group changes one time per reason, knows its servers, and keeps its pool right.

orchestration-api and orchestration-worker are the real ones; compute, the load balancer, images and networks are one stand-in.
"""
import json
import threading
from datetime import timedelta

import pytest
import requests
from services.orchestration_worker.app import main as w

from tests.orchestration.test_history_internal import ADMIN, TOKEN, env  # noqa: F401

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
        self.servers, self.pool, self.cpu, self.known = {}, [], {}, {"/images/i", "/flavors/f", "/networks/n", "/pools/p"}
        self.sent, self.fail, self.before, self.n, self.lock = [], {}, None, 0, threading.Lock()

    def request(self, method, service, path, headers=None, json=None, timeout=None):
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
                return Answer(201, {})
            sid = path.rsplit("/", 1)[1]
            return Answer(204) if sid in self.pool and not self.pool.remove(sid) else Answer(404)
        return Answer(200, {"id": path.rsplit("/", 1)[1]}) if path in self.known else Answer(404)

    def _compute(self, method, path, body):
        if method == "POST":
            return Answer(201, self.make(body["name"]))
        found = next((s for s in self.servers.values() if path.split("/")[2] in (s["id"], s["name"])), None)
        if found and method == "DELETE":
            del self.servers[found["id"]]
        return Answer(200, found) if found else Answer(404)

    def make(self, name, project="p1", status="ACTIVE"):
        with self.lock:
            self.n += 1
            s = {"id": f"srv{self.n}", "name": name, "project_id": project, "status": status, "ip_address": f"10.0.0.{self.n}"}
            self.servers[s["id"]] = s
            return s


@pytest.fixture
def cloud(env, monkeypatch):  # noqa: F811
    c, s = Cloud(), env.m.scaling
    c.env, c.s, client = env, s, env.client
    client.headers["Authorization"] = "Bearer t"
    monkeypatch.setattr(s.catalog, "request", c.request)
    monkeypatch.setattr(s, "_listing", lambda: {x["id"]: dict(x) for x in c.servers.values()})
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
    c.make_group = lambda **k: _ok(client.post("/scaling-groups", json={**BODY, **k}))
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
            for f in ("created_at", "last_scale_out_at", "last_scale_in_at", "requested_at"):
                if getattr(row, f, None):
                    setattr(row, f, getattr(row, f) - timedelta(seconds=seconds))
        db.commit()


# ---- the minimum ----

def test_a_new_group_comes_to_its_minimum(cloud):
    g = cloud.make_group(min_instances=2)
    cloud.rounds(2)
    assert len(cloud.servers) == 2 and [m["status"] for m in cloud.members(g)] == ["active"] * 2
    assert "minimum" in cloud.history(g)[0]["reason"] and cloud.show(g)["last_scale_out_at"] is None


def test_a_server_that_cannot_be_made_is_tried_again_in_the_next_round(cloud):
    g = cloud.make_group(min_instances=2)
    cloud.fail[("POST", "compute")] = 413
    cloud.rounds()
    assert cloud.members(g) == [] and len([s for s in cloud.sent if s[0] == "POST" and s[1] == "compute"]) == 1
    cloud.fail.clear()
    cloud.rounds()
    assert len(cloud.members(g)) == 2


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
    sid = cloud.do(g, "scale-out").json()["server_id"]
    for status, seen in (("ERROR", "error"), ("SHUTOFF", "active")):
        cloud.servers[sid]["status"] = status
        cloud.rounds()
        assert cloud.members(g)[0]["status"] == seen


# ---- once, not once per caller ----

def test_three_workers_and_one_high_cpu_make_one_server(cloud):
    g = cloud.make_group(target_cpu_percent=50, cooldown_seconds=0)
    cloud.do(g, "scale-out")
    cloud.cpu["srv1"] = 90
    seen, instances = cloud.show(g), cloud.members(g)
    for _ in range(3):
        w._check_group(seen, instances)
    assert len(cloud.servers) == 2


def test_a_worker_with_an_old_view_of_the_group_keeps_to_the_cooldown(cloud):
    g = cloud.make_group(target_cpu_percent=50, cooldown_seconds=300)
    cloud.do(g, "scale-out")
    cloud.age(g, 1000)
    cloud.cpu["srv1"] = 90
    before = cloud.show(g)
    w._check_group(before, cloud.members(g))
    cloud.cpu["srv2"] = 90
    w._check_group(before, cloud.members(g))
    assert len(cloud.servers) == 2


def test_a_request_of_an_alarm_is_done_once(cloud):
    g = cloud.make_group(target_cpu_percent=None, cooldown_seconds=0)
    ask = {"project_id": "p1", "action": "scale_out", "reason": "Alarm hot"}
    assert cloud.env.client.post(f"/internal/scaling-groups/{g['id']}/scale", json=ask, headers=INTERNAL).status_code == 202
    seen = cloud.show(g)
    w._check_group(seen, [])
    w._check_group(seen, cloud.members(g))
    assert len(cloud.servers) == 1 and cloud.show(g)["requested_action"] is None and cloud.history(g)[0]["reason"] == "Alarm hot"


def test_a_request_that_failed_is_tried_again(cloud):
    g = cloud.make_group(target_cpu_percent=None)
    cloud.env.client.post(f"/internal/scaling-groups/{g['id']}/scale", json={"project_id": "p1", "action": "scale_out", "reason": "hot"}, headers=INTERNAL)
    cloud.fail[("POST", "compute")] = 500
    cloud.rounds()
    assert cloud.show(g)["requested_action"] == "scale_out" and cloud.show(g)["last_scale_out_at"] is None and cloud.members(g) == []
    cloud.fail.clear()
    cloud.rounds()
    assert len(cloud.servers) == 1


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
    for _ in range(2):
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
    r = cloud.do(g, "scale-out")
    assert r.status_code == 502 and [m["status"] for m in cloud.members(g)] == ["creating"]
    cloud.before = None
    cloud.rounds()
    assert [(m["server_id"], m["status"]) for m in cloud.members(g)] == [("srv1", "active")] and len(cloud.history(g)) == 1


def test_an_error_of_a_proxy_does_not_say_that_there_is_no_server(cloud, monkeypatch):
    g, real = cloud.make_group(), cloud.request

    def proxy(method, service, path, **k):
        r = real(method, service, path, **k)
        return Answer(504, None) if method == "POST" and service == "compute" else r   # <html>504 Gateway Time-out</html>
    monkeypatch.setattr(cloud.s.catalog, "request", proxy)
    assert cloud.do(g, "scale-out").status_code == 502 and len(cloud.servers) == 1
    cloud.rounds()
    assert [m["server_id"] for m in cloud.members(g)] == ["srv1"]


def test_the_place_of_a_server_that_never_came_is_free_after_ten_minutes(cloud):
    g = cloud.make_group()
    cloud.fail[("POST", "compute")] = requests.ReadTimeout("60 s")
    cloud.do(g, "scale-out")
    cloud.fail.clear()
    cloud.rounds()
    assert [m["status"] for m in cloud.members(g)] == ["creating"]
    cloud.age(g, 601)
    cloud.rounds()
    assert cloud.members(g) == []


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
    assert cloud.do(g, "scale-out").json()["status"] == "joining"
    cloud.fail.clear()
    cloud.rounds()
    assert cloud.pool == ["srv1"] and cloud.members(g)[0]["status"] == "active"


def test_a_server_that_goes_while_it_comes_into_the_pool_does_not_stay_there(cloud):
    g = cloud.make_group(load_balancer_pool_id="p")

    def gone(method, service, path):
        if method == "POST" and service == "load-balancer":
            cloud.before = None
            assert cloud.do(g, "scale-in").status_code == 200
    cloud.before = gone
    assert cloud.do(g, "scale-out").status_code == 409
    assert (cloud.pool, cloud.servers, cloud.members(g)) == ([], {}, [])


@pytest.mark.parametrize("service", ["load-balancer", "compute"])
def test_a_server_that_cannot_be_removed_stays_a_member_that_works(cloud, service):
    g = cloud.make_group(load_balancer_pool_id="p")
    cloud.do(g, "scale-out")
    cloud.fail[("DELETE", service)] = 503
    r = cloud.do(g, "scale-in")
    assert r.status_code == 502 and "it does not work" in r.json()["detail"] and cloud.show(g)["last_scale_in_at"] is None
    cloud.fail.clear()
    cloud.rounds()
    assert cloud.pool == ["srv1"] == [m["server_id"] for m in cloud.members(g)] and cloud.members(g)[0]["status"] == "active"


# ---- the CPU ----

def test_a_group_does_not_shrink_while_the_cpu_of_a_server_is_unknown(cloud):
    g = cloud.make_group(target_cpu_percent=50)
    for _ in range(3):
        cloud.do(g, "scale-out")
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
    assert cloud.do(g, "scale-out").status_code == 409 and cloud.servers == {}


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

def test_a_member_scales_as_themself_and_an_admin_as_the_group(cloud):
    g, url = cloud.make_group(), None
    url = f"/scaling-groups/{g['id']}/scale-out"
    cloud.env.client.post(url, headers={"Authorization": "Bearer mine"})
    assert cloud.sent[-1][3] == {"Authorization": "Bearer mine"}
    cloud.env.as_(ADMIN)
    cloud.env.client.post(url, headers={"Authorization": "Bearer admins"})
    claims = json.loads(cloud.sent[-1][3]["X-Caller-Claims"])
    assert (claims["sub"], claims["project_id"], claims["role"]) == (f"autoscale:{g['id']}", "p1", "member")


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
    assert len(cloud.do(g, "scale-out").json()["server_name"]) <= 128


def test_the_worker_goes_on_when_one_group_fails(cloud, monkeypatch):
    a, b = cloud.make_group(min_instances=1), cloud.make_group(name="b", min_instances=1)
    real = w._tend
    monkeypatch.setattr(w, "_tend", lambda gid: (_ for _ in ()).throw(RuntimeError("x")) if gid == a["id"] else real(gid))
    cloud.rounds()
    assert len(cloud.members(b)) == 1


