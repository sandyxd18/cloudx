"""Broken servers of a scaling group are replaced, old ones are renewed step by step, and users can keep, take out and bring in single ones."""
from datetime import timedelta

import pytest

from tests.orchestration.test_history_internal import env  # noqa: F401
from tests.orchestration.test_scaling_changes import Answer, cloud  # noqa: F401


@pytest.fixture
def c(cloud, monkeypatch):  # noqa: F811
    """The cloud, with nodes that can go silent and a pool with a health monitor."""
    cloud.ha = True
    cloud.dead, cloud.forced, cloud.offline, cloud.monitor = set(), set(), set(), {"delay": 5, "timeout": 5, "max_retries": 3}
    request = cloud.request

    def more(method, service, path, headers=None, json=None, timeout=None):
        hosts = {s["host"] for s in cloud.servers.values()}
        if (method, service) in cloud.fail and service in ("ha", "compute") and method == "GET":
            return Answer(cloud.fail[(method, service)], {"detail": "it does not work"})
        if (service, path) == ("compute", "/os-services"):
            return Answer(200, {"services": [{"host": h, "forced_down": h in cloud.forced} for h in hosts]})
        if (service, path) == ("ha", "/internal/hosts"):
            return Answer(200, {"hosts": [{"host": h, "silent": h in cloud.dead} for h in hosts]}) if cloud.ha else Answer(404, {"detail": "Not Found"})
        if (method, service, path) == ("GET", "load-balancer", "/pools/p") and "X-Caller-Claims" in (headers or {}):
            return Answer(200, {"id": "p", "health_monitor": cloud.monitor, "members": [
                {"instance_id": s, "operating_status": "OFFLINE" if s in cloud.offline and cloud.monitor else "ONLINE"} for s in cloud.pool]})
        return request(method, service, path, headers, json, timeout)
    monkeypatch.setattr(cloud.s.catalog, "request", more)
    make = cloud.make_group
    cloud.make_group = lambda **k: make(**{"replace_broken": True, **k})
    cloud.api = cloud.env.client
    cloud.url = lambda g, *more: "/".join([f"/scaling-groups/{g['id']}", *more])
    cloud.ids = lambda g: [m["server_id"] for m in cloud.members(g)]
    cloud.versions = lambda g: sorted(m["template_version"] for m in cloud.members(g))
    return cloud


def pass_time(c, g, seconds):
    """One upkeep, then `seconds` go by, then another one."""
    c.rounds()
    c.age(g, seconds)
    with c.env.m.SessionLocal() as db:
        for m in db.query(c.env.m.ScalingGroupInstance).filter_by(group_id=g["id"]):
            for f in ("broken_since", "ready_at"):
                if getattr(m, f):
                    setattr(m, f, getattr(m, f) - timedelta(seconds=seconds))
        db.commit()
    c.rounds()


def grown(c, n=3, **k):
    """A group whose servers have been working for a while."""
    g = c.make_group(**{"desired_instances": n, **k})
    pass_time(c, g, 1000)
    assert all(m["ready"] for m in c.members(g)), c.members(g)
    return g


# ---- broken servers ----

def test_a_server_in_error_is_replaced_after_a_minute(c):
    g = grown(c)
    c.servers["srv2"]["status"] = "ERROR"
    c.rounds(2)
    m = next(m for m in c.members(g) if m["server_id"] == "srv2")
    assert m["status"] == "error" and "ERROR" in m["problem"] and len(c.servers) == 3
    pass_time(c, g, 61)
    assert c.ids(g) == ["srv1", "srv3", "srv4"] and "srv2" not in c.servers and c.show(g)["desired_instances"] == 3
    h = c.history(g)
    assert (h[1]["action"], h[1]["server_id"]) == ("replace", "srv2") and "ERROR" in h[1]["reason"] and h[0]["action"] == "scale_out"
    assert [p["server_id"] for k, p in c.events if k == "scaling_group.replace"] == ["srv2"]


def test_a_server_that_somebody_deleted_is_made_again(c):
    g = grown(c)
    del c.servers["srv1"]
    c.rounds(2)
    assert len(c.members(g)) == 3 == c.show(g)["desired_instances"]


def test_a_group_that_does_not_replace_leaves_its_servers(c):
    g = grown(c, replace_broken=False)
    c.servers["srv2"]["status"] = "ERROR"
    pass_time(c, g, 5000)
    assert "srv2" in c.servers and next(m for m in c.members(g) if m["server_id"] == "srv2")["problem"]
    c.set(g, replace_broken=True)
    c.rounds()
    assert "srv2" not in c.servers and len(c.members(g)) == 3


@pytest.mark.parametrize("status", ["SHUTOFF", "PAUSED", "SUSPENDED", "RESCUE", "REBOOT", "MIGRATING", "REBUILD"])
def test_a_server_that_a_user_stopped_is_not_broken(c, status):
    g = grown(c, load_balancer_pool_id="p", health_check="load-balancer")
    c.servers["srv2"]["status"] = status
    c.offline.add("srv2")
    pass_time(c, g, 5000)
    assert "srv2" in c.servers and len(c.members(g)) == 3


def test_a_server_that_works_again_in_time_stays(c):
    g = grown(c)
    c.servers["srv2"]["status"] = "ERROR"
    pass_time(c, g, 50)
    c.servers["srv2"]["status"] = "ACTIVE"
    c.rounds()
    c.servers["srv2"]["status"] = "ERROR"
    pass_time(c, g, 50)
    assert "srv2" in c.servers


@pytest.mark.parametrize("how", ["dead", "forced"])
def test_a_dead_node_gets_ten_minutes(c, how):
    c.nodes = 4
    g = grown(c, n=4)
    node = c.servers["srv2"]["host"]
    getattr(c, how).add(node)
    pass_time(c, g, 500)
    assert "srv2" in c.servers and node in next(m for m in c.members(g) if m["server_id"] == "srv2")["problem"]
    pass_time(c, g, 101)
    assert "srv2" not in c.servers and len(c.members(g)) == 4


def test_nothing_is_known_to_be_dead_without_ha_api(c):
    """Those that were forced down are known all the same. And when nobody at all was heard, it is ha-api that was away."""
    c.nodes, c.ha = 4, False
    g = grown(c, n=4)
    c.dead.add(c.servers["srv2"]["host"])
    pass_time(c, g, 5000)
    assert "srv2" in c.servers and not [m for m in c.members(g) if m["problem"]]
    c.ha, c.dead = True, {f"n{i}" for i in range(9)} | {s["host"] for s in c.servers.values()}
    pass_time(c, g, 5000)
    assert "srv2" in c.servers and not [m for m in c.members(g) if m["problem"]]
    c.ha, c.dead = False, set()
    c.forced.add(c.servers["srv2"]["host"])
    c.rounds()
    pass_time(c, g, 601)
    assert "srv2" not in c.servers


def test_a_server_that_was_moved_off_its_dead_node_stays(c):
    c.nodes = 4
    g = grown(c, n=4)
    c.dead.add(c.servers["srv2"]["host"])
    pass_time(c, g, 500)
    c.servers["srv2"]["host"] = c.servers["srv1"]["host"]   # by instance HA
    pass_time(c, g, 500)
    assert "srv2" in c.servers and not [m for m in c.members(g) if m["problem"]]


def test_a_node_is_not_dead_because_nobody_can_say(c):
    c.nodes = 4
    g = grown(c, n=4)
    c.dead.add(c.servers["srv2"]["host"])
    c.fail[("GET", "ha")] = 503
    pass_time(c, g, 5000)
    assert "srv2" in c.servers and c.show(g)["problem"] is None


def test_the_health_check_of_the_pool(c):
    g = grown(c, load_balancer_pool_id="p", health_check="load-balancer")
    c.offline.add("srv2")
    pass_time(c, g, 100)
    assert "srv2" in c.servers
    pass_time(c, g, 30)
    assert "srv2" not in c.servers and "srv2" not in c.pool and len(c.members(g)) == 3
    c.offline.add("srv1")   # a group that only looks at the servers does not mind
    c.set(g, health_check="server")
    pass_time(c, g, 5000)
    assert "srv1" in c.servers


def test_a_new_server_has_time_to_get_ready(c):
    g = c.make_group(desired_instances=1, load_balancer_pool_id="p", health_check="load-balancer", grace_seconds=600)
    c.offline.add("srv1")
    pass_time(c, g, 550)
    assert "srv1" in c.servers and not c.members(g)[0]["ready"] and c.members(g)[0]["problem"] is None
    pass_time(c, g, 60)
    pass_time(c, g, 130)
    assert "srv1" not in c.servers


def test_only_one_at_a_time(c):
    g = grown(c, n=5)
    for s in ("srv1", "srv2"):
        c.servers[s]["status"] = "ERROR"
    pass_time(c, g, 61)
    assert len({"srv1", "srv2"} & set(c.servers)) == 1 and len(c.members(g)) == 5
    c.rounds(2)
    assert len({"srv1", "srv2"} & set(c.servers)) == 1
    pass_time(c, g, 61)
    assert not {"srv1", "srv2"} & set(c.servers) and len(c.members(g)) == 5


def test_when_most_servers_look_broken_nothing_is_replaced(c):
    g = grown(c, n=4)
    for s in ("srv1", "srv2", "srv3"):
        c.servers[s]["status"] = "ERROR"
    pass_time(c, g, 5000)
    c.rounds(3)
    assert len(c.servers) == 4 and "3 of 4" in c.show(g)["problem"]
    assert [k for k, _ in c.events].count("scaling_group.error") == 1
    c.servers["srv1"]["status"] = c.servers["srv2"]["status"] = "ACTIVE"
    c.rounds()
    assert "srv3" not in c.servers and len(c.members(g)) == 4
    c.rounds()
    assert c.show(g)["problem"] is None


def test_a_group_of_one_is_replaced_too(c):
    g = grown(c, n=1)
    c.servers["srv1"]["status"] = "ERROR"
    pass_time(c, g, 61)
    assert c.ids(g) == ["srv2"]


def test_servers_that_never_work_are_made_with_longer_and_longer_pauses(c):
    g = c.make_group(desired_instances=1)
    make = c.make
    c.make = lambda name, project="p1", status="ERROR", zone=None: make(name, project, "ERROR", zone)
    c.servers["srv1"]["status"] = "ERROR"
    for n, pause in enumerate((30, 60, 120, 240), 2):
        pass_time(c, g, 61)
        assert c.members(g) == [] and "ERROR" in c.show(g)["problem"]
        c.age(g, pause - 5)
        c.rounds()
        assert c.members(g) == []
        c.age(g, 6)
        c.rounds()
        assert c.ids(g) == [f"srv{n}"]


def test_a_locked_or_protected_server_is_not_replaced(c):
    g = grown(c)
    c.servers["srv1"].update(status="ERROR", locked=True)
    assert c.api.put(c.url(g, "instances", "srv1"), json={"protected": True}).json()["protected"]
    pass_time(c, g, 5000)
    assert "srv1" in c.servers
    c.servers["srv1"]["locked"] = False
    c.rounds()
    assert "srv1" in c.servers
    c.api.put(c.url(g, "instances", "srv1"), json={"protected": False})
    c.rounds()
    assert "srv1" not in c.servers


def test_the_health_check_of_a_pool_needs_a_pool(c):
    r = c.api.post("/scaling-groups", json={"name": "x", "image_id": "i", "flavor_id": "f", "network_id": "n", "health_check": "load-balancer"})
    assert r.status_code == 422
    g = c.make_group()
    assert c.set(g, health_check="load-balancer").status_code == 400


# ---- the servers follow the template ----

def refresh(c, g, **body):
    r = c.api.post(c.url(g, "refresh"), json=body)
    assert r.status_code == 200, r.text
    return r.json()


def test_a_refresh_makes_the_new_one_first(c):
    g = grown(c, n=2)
    c.set(g, volume_size=9)
    assert c.show(g)["outdated_count"] == 2
    assert refresh(c, g)["refresh"]["status"] == "running"
    assert c.versions(g) == [1, 1, 2]
    c.rounds(3)
    assert c.versions(g) == [1, 1, 2]   # it is not ready yet
    pass_time(c, g, 301)
    assert c.versions(g) == [1, 2, 2] and c.show(g)["desired_instances"] == 2
    pass_time(c, g, 301)
    assert c.versions(g) == [2, 2]
    c.rounds()
    s = c.show(g)
    assert (s["refresh"]["status"], s["outdated_count"], s["problem"]) == ("done", 0, None) and s["refresh"]["finished_at"]
    assert [h["action"] for h in c.history(g)].count("refresh") == 2
    assert [h["reason"] for h in c.history(g) if h["action"] == "scale_out"][0] == "The servers are renewed from version 2 of the template"
    assert [p["status"] for k, p in c.events if k == "scaling_group.refresh"] == ["running", "done"]


def test_a_refresh_at_the_maximum_takes_an_old_one_first(c):
    g = grown(c, n=3, max_instances=3)
    c.set(g, volume_size=9)
    refresh(c, g)
    for left in ([1, 1, 2], [1, 2, 2], [2, 2, 2]):
        assert c.versions(g) == left and len(c.servers) == 3
        pass_time(c, g, 301)
    assert c.show(g)["refresh"]["status"] == "done"


def test_a_refresh_waits_for_the_health_check_of_the_pool(c):
    g = grown(c, n=2, load_balancer_pool_id="p", health_check="load-balancer")
    c.set(g, volume_size=9)
    c.offline.add("srv3")
    refresh(c, g)
    pass_time(c, g, 100)
    assert c.versions(g) == [1, 1, 2]
    c.offline.clear()
    c.rounds()
    assert c.versions(g) == [1, 2, 2]


def test_a_refresh_stops_when_a_new_server_does_not_work(c):
    g = grown(c, n=2)
    c.set(g, volume_size=9)
    refresh(c, g)
    c.servers["srv3"]["status"] = "ERROR"
    c.rounds()
    s = c.show(g)
    assert s["refresh"]["status"] == "failed" and "ERROR" in s["refresh"]["message"]
    c.rounds(3)
    assert c.ids(g) == ["srv1", "srv2"] and "srv3" not in c.servers   # the one too many goes, and it is the broken one
    assert [p["status"] for k, p in c.events if k == "scaling_group.refresh"] == ["running", "failed"]


def test_a_node_that_is_silent_for_a_moment_does_not_stop_a_refresh(c):
    """The heartbeats of a node were late once: the refresh failed, and the new server went without finishing its connections."""
    c.nodes = 4
    g = grown(c, n=2, load_balancer_pool_id="p", health_check="load-balancer")
    c.set(g, volume_size=9)
    c.offline.add("srv3")
    refresh(c, g)
    c.dead.add(c.servers["srv3"]["host"])
    c.rounds(2)
    m = next(m for m in c.members(g) if m["server_id"] == "srv3")
    assert c.show(g)["refresh"]["status"] == "running" and m["status"] == "active" and "does not answer" in m["problem"]
    pass_time(c, g, 601)
    assert "srv3" not in c.servers and c.show(g)["refresh"]["status"] == "running"   # a node that is dead is not the fault of the template
    for _ in range(4):
        pass_time(c, g, 601)
    assert c.versions(g) == [2, 2] and c.show(g)["refresh"]["status"] == "done"


@pytest.mark.parametrize("wrong, stops", [(413, True), (400, True), (503, False)])
def test_a_refresh_stops_when_a_server_is_refused(c, wrong, stops):
    g = grown(c, n=2)
    c.set(g, volume_size=9)
    c.fail[("POST", "compute")] = wrong
    refresh(c, g)
    assert c.show(g)["refresh"]["status"] == ("failed" if stops else "running") and c.versions(g) == [1, 1]
    c.fail.clear()
    c.age(g, 40)
    c.rounds()
    assert c.versions(g) == ([1, 1] if stops else [1, 1, 2])


def test_a_refresh_can_be_cancelled(c):
    g = grown(c, n=3)
    c.set(g, volume_size=9)
    refresh(c, g)
    pass_time(c, g, 301)
    r = c.api.delete(c.url(g, "refresh"))
    assert r.status_code == 200 and r.json()["refresh"]["status"] == "cancelled"
    pass_time(c, g, 5000)
    assert len(c.members(g)) == 3 and 1 in c.versions(g)
    assert c.api.delete(c.url(g, "refresh")).status_code == 409


def test_one_at_a_time_while_the_group_grows_too(c):
    """The new server was taken for one that somebody had asked for, so the next broken one went before it was ready."""
    g = grown(c, n=3, load_balancer_pool_id="p", health_check="load-balancer")
    for s in ("srv1", "srv2"):
        c.servers[s]["status"] = "ERROR"
    c.rounds()
    pass_time(c, g, 100)
    assert "2 of 3" in c.show(g)["problem"]
    c.offline |= {f"srv{i}" for i in range(4, 9)}
    c.scale(g, 4)
    c.rounds(3)
    assert [h["action"] for h in c.history(g)].count("replace") == 1
    c.offline.clear()
    pass_time(c, g, 100)
    assert [h["action"] for h in c.history(g)].count("replace") == 2


def test_several_at_once(c):
    g = grown(c, n=6, max_instances=9)
    c.set(g, volume_size=9)
    refresh(c, g, at_once=2)
    assert c.versions(g) == [1] * 6 + [2] * 2
    pass_time(c, g, 301)
    assert c.versions(g) == [1] * 4 + [2] * 4
    assert c.api.post(c.url(g, "refresh"), json={}).status_code == 409   # one at a time


def test_a_refresh_with_nothing_to_do_is_done(c):
    g = grown(c, n=2)
    assert refresh(c, g)["refresh"]["status"] == "done" and len(c.servers) == 2


def test_a_refresh_passes_over_locked_and_protected_servers(c):
    g = grown(c, n=3)
    c.set(g, volume_size=9)
    c.servers["srv1"]["locked"] = True
    c.api.put(c.url(g, "instances", "srv2"), json={"protected": True})
    refresh(c, g)
    for _ in range(4):
        pass_time(c, g, 301)
    s = c.show(g)
    assert s["refresh"]["status"] == "done" and "2" in s["refresh"]["message"] and c.ids(g)[:2] == ["srv1", "srv2"] and c.versions(g) == [1, 1, 2]


def test_scaling_goes_on_during_a_refresh(c):
    g = grown(c, n=3)
    c.set(g, volume_size=9)
    refresh(c, g)
    c.scale(g, 4)
    assert c.versions(g) == [1, 1, 1, 2, 2]
    c.scale(g, 1)
    c.rounds()
    assert c.versions(g) == [2]   # the old ones go first


# ---- single servers ----

def test_a_protected_server_is_never_deleted_by_its_group(c):
    g = grown(c, n=3)
    for s in ("srv1", "srv3"):
        assert c.api.put(c.url(g, "instances", s), json={"protected": True}).status_code == 200
    c.scale(g, 0)
    c.rounds(2)
    assert c.ids(g) == ["srv1", "srv3"] and "protected" in c.show(g)["problem"]
    r = c.api.delete(c.url(g))
    assert r.status_code == 409 and "protected" in r.json()["detail"]
    assert c.api.delete(c.url(g) + "?keep_servers=true").status_code == 204 and set(c.servers) == {"srv1", "srv3"}


def test_a_server_is_taken_out(c):
    g = grown(c, n=3, load_balancer_pool_id="p")
    r = c.api.post(c.url(g, "detach"), json={"server": c.members(g)[1]["server_name"]})
    assert r.status_code == 200 and r.json()["desired_instances"] == 2
    c.rounds()
    assert "srv2" in c.servers and "srv2" not in c.pool and c.ids(g) == ["srv1", "srv3"]
    assert c.history(g)[0]["action"] == "detach"
    c.api.post(c.url(g, "detach"), json={"server": "srv3", "replace": True})
    c.rounds()
    assert c.ids(g) == ["srv1", "srv4"] and "srv3" in c.servers


def test_a_server_that_is_taken_out_finishes_its_connections(c):
    g = grown(c, n=2, load_balancer_pool_id="p", drain_seconds=60)
    c.api.post(c.url(g, "detach"), json={"server": "srv1"})
    assert c.weights == {"srv1": 0} and "srv1" in c.pool and c.members(g)[0]["status"] == "draining"
    c.age(g, 61)
    c.rounds()
    assert "srv1" not in c.pool and "srv1" in c.servers and c.ids(g) == ["srv2"]


def test_the_minimum_holds_when_a_server_is_taken_out(c):
    g = grown(c, n=2, min_instances=2)
    r = c.api.post(c.url(g, "detach"), json={"server": "srv1"})
    assert r.status_code == 400 and "minimum" in r.json()["detail"]
    assert c.api.post(c.url(g, "detach"), json={"server": "nobody"}).status_code == 404


def test_a_deleted_group_leaves_the_server_that_was_taken_out_just_before(c):
    g = grown(c, n=2, load_balancer_pool_id="p", drain_seconds=60)
    c.api.post(c.url(g, "detach"), json={"server": "srv1"})
    c.api.delete(c.url(g))
    c.rounds(2)
    assert set(c.servers) == {"srv1"} and c.pool == []


def test_a_server_is_brought_in(c):
    g = grown(c, n=1, load_balancer_pool_id="p")
    pet = c.make("pet")
    r = c.api.post(c.url(g, "attach"), json={"server": "pet"})
    assert r.status_code == 200 and r.json()["desired_instances"] == 2, r.text
    c.rounds()
    m = c.members(g)[1]
    assert (m["server_id"], m["protected"], m["template_version"], m["status"]) == (pet["id"], True, 0, "active") and pet["id"] in c.pool
    assert c.history(g)[0]["action"] == "attach"
    c.scale(g, 0)
    c.rounds()
    assert set(c.servers) == {pet["id"]}
    assert c.api.post(c.url(g, "attach"), json={"server": "pet"}).status_code == 409   # it is there already


def test_what_cannot_be_brought_in(c):
    g = grown(c, n=1, max_instances=2)
    other = c.make_group(name="other", desired_instances=1)
    say = lambda s: c.api.post(c.url(g, "attach"), json={"server": s})   # noqa: E731
    assert say("nobody").status_code == 400
    assert say(c.ids(other)[0]).status_code == 409   # it belongs to another group
    c.make("theirs", project="p2")
    assert say("theirs").status_code == 400
    c.make("off", status="SHUTOFF")
    assert say("off").status_code == 409
    c.make("one")
    c.make("two")
    assert say("one").status_code == 200
    r = say("two")
    assert r.status_code == 400 and "2" in r.json()["detail"]


def test_a_server_that_was_brought_in_without_protection_goes_like_the_others(c):
    g = grown(c, n=1)
    c.make("pet")
    c.api.post(c.url(g, "attach"), json={"server": "pet", "protected": False})
    c.scale(g, 1)
    c.rounds()
    assert c.ids(g) == ["srv1"]


# ---- odd moments ----

def test_the_servers_are_not_known(c, monkeypatch):
    g = grown(c)
    c.servers["srv1"]["status"] = "ERROR"
    c.rounds()

    def away(age=10):
        raise ValueError("no list")
    with monkeypatch.context() as mp:
        mp.setattr(c.s, "_listing", away)
        pass_time(c, g, 5000)
    assert "srv1" in c.servers


def test_a_pool_whose_health_is_not_known_breaks_nobody(c):
    g = grown(c, load_balancer_pool_id="p", health_check="load-balancer")
    c.offline |= {"srv1"}
    c.rounds()
    c.fail[("GET", "load-balancer")] = 503
    real = c.s.catalog.request

    def broken(method, service, path, **kw):
        return Answer(503, {"detail": "away"}) if (method, service) == ("GET", "load-balancer") else real(method, service, path, **kw)
    c.s.catalog.request = broken
    try:
        pass_time(c, g, 5000)
    finally:
        c.s.catalog.request = real
    assert "srv1" in c.servers


def test_a_pool_without_a_health_monitor_goes_by_the_time(c):
    c.monitor = None
    g = c.make_group(desired_instances=1, load_balancer_pool_id="p", health_check="load-balancer")
    pass_time(c, g, 200)
    assert not c.members(g)[0]["ready"]
    pass_time(c, g, 101)
    assert c.members(g)[0]["ready"]


def test_a_broken_old_server_goes_in_a_refresh_without_a_replacement_from_the_old_template(c):
    g = grown(c, n=3)
    c.set(g, volume_size=9)
    c.servers["srv2"]["status"] = "ERROR"
    refresh(c, g)
    for _ in range(4):
        pass_time(c, g, 301)
    assert c.versions(g) == [2, 2, 2] and c.show(g)["refresh"]["status"] == "done"


def test_enough_servers_work_during_a_whole_refresh(c):
    """Counted at every call: never fewer working servers than wanted, never more servers than the maximum."""
    g = grown(c, n=4, max_instances=5, load_balancer_pool_id="p", health_check="load-balancer")
    c.set(g, volume_size=9)
    low, high = [], []

    def look(method, service, path):
        low.append(len(c.servers))
        high.append(len([s for s in c.servers.values()]))
    c.before = look
    refresh(c, g, at_once=3)
    for _ in range(6):
        pass_time(c, g, 100)
    assert c.versions(g) == [2] * 4 and c.show(g)["refresh"]["status"] == "done" and min(low) >= 4 and max(high) <= 5


def test_two_refreshes_after_another_and_a_new_template_in_the_middle(c):
    g = grown(c, n=2)
    c.set(g, volume_size=9)
    refresh(c, g)
    pass_time(c, g, 301)
    c.set(g, volume_size=10)
    for _ in range(6):
        pass_time(c, g, 301)
    assert c.versions(g) == [3, 3] and c.show(g)["refresh"]["status"] == "done"
    c.set(g, volume_size=11)
    assert refresh(c, g)["refresh"]["status"] == "running"


def test_a_group_of_an_older_version_does_not_replace(c):
    """Its row was made without the new columns."""
    from sqlalchemy import insert
    m = c.env.m
    with m.engine.begin() as cx:
        cx.execute(insert(m.ScalingGroup.__table__).values(id="g9", project_id="p1", name="ancient", launch_template_id="default", image_id="i", flavor_id="f", network_id="n"))
    g = c.show({"id": "g9"})
    assert (g["replace_broken"], g["health_check"], g["grace_seconds"], g["refresh"]) == (False, "server", 300, None)


@pytest.mark.parametrize("path, body", [("attach", {"server": "x"}), ("detach", {"server": "srv1"}), ("refresh", {})])
def test_others_do_not_reach_the_group(c, path, body):
    g = grown(c, n=1)
    c.env.as_({"sub": "u2", "role": "member", "roles": ["member"], "project_id": "p2"})
    assert c.api.post(c.url(g, path), json=body).status_code == 404
    assert c.api.put(c.url(g, "instances", "srv1"), json={"protected": True}).status_code == 404
    assert c.api.delete(c.url(g, "refresh")).status_code == 404
