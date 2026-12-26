"""Names, restart policy, resize, quotas, room on the nodes and nodes that are away."""
import importlib
from datetime import timedelta

import pytest

from tests.container.test_container_api import BODY, ct  # noqa: F401
from tests.container.test_worker_loop import node  # noqa: F401


GHOST = "01234567-89ab-cdef-0123-456789abcdef"


def m():
    return importlib.import_module("services.container.app.main")


def beat(c, host="node1", **k):
    return c.get(f"/internal/ct-agent/{host}", params=k).json()["containers"]


def mk(c, name="web", **k):
    return c.post("/containers", json={**BODY, "name": name, **k})


def away(host="node1", **ago):
    with m().SessionLocal() as s:
        s.get(m().Host, host).seen_at = m().now() - timedelta(**ago)
        s.commit()


@pytest.mark.parametrize("name", ["", "a b", "-a", "a" * 64, "a/b", "a\n"])
def test_names(ct, name):  # noqa: F811
    beat(ct)
    assert mk(ct, name).status_code == 422
    assert mk(ct, "Web_1.x-y").status_code == 201


def test_restart_policy_and_exit_code(ct):  # noqa: F811
    beat(ct)
    assert mk(ct, restart_policy="sometimes").status_code == 422
    assert mk(ct).json()["restart_policy"] == "always"
    c = mk(ct, "job", restart_policy="no").json()
    assert (c["restart_policy"], c["exit_code"], c["port_id"]) == ("no", None, "port1")
    ct.post("/internal/ct-agent/node1/report", json={"containers": {c["id"]: {"state": "stopped", "exit_code": 0}}})
    assert ct.get(f"/containers/{c['id']}").json()["exit_code"] == 0
    assert ct.post(f"/containers/{c['id']}/start").json()["exit_code"] is None
    assert [x["restart_policy"] for x in beat(ct)] == ["always", "no"]


def test_change_a_container(ct):  # noqa: F811
    beat(ct)
    cid, other = mk(ct).json()["id"], mk(ct, "other").json()["id"]
    url = f"/containers/{cid}"
    r = ct.patch(url, json={"name": "shop", "cpu": 2, "memory_mb": 512, "restart_policy": "on-failure"})
    assert r.status_code == 200 and {k: r.json()[k] for k in ("name", "cpu", "memory_mb", "restart_policy")} == {"name": "shop", "cpu": 2, "memory_mb": 512, "restart_policy": "on-failure"}
    assert ct.patch(url, json={"cpu": 1}).json()["memory_mb"] == 512
    assert next(x for x in beat(ct) if x["id"] == cid)["cpu"] == 1
    for bad in ({"cpu": 9}, {"memory_mb": 1}, {"cpu": None}, {"name": None}, {"image": "x"}, {}, {"name": "a b"}):
        assert ct.patch(url, json=bad).status_code == 422, bad
    assert ct.patch(f"/containers/{other}", json={"name": "shop"}).status_code == 409
    ct.who.update(project_id="p2")
    assert ct.patch(url, json={"cpu": 1}).status_code == 404


def test_quota(ct, monkeypatch):  # noqa: F811
    beat(ct)
    limits = {"max_containers": 2, "max_container_vcpus": 2, "max_container_ram_mb": 1024}

    class R:
        raise_for_status = staticmethod(lambda: None)
        json = staticmethod(lambda: limits)
    monkeypatch.setattr(m().requests, "get", lambda *a, **k: R)
    a = mk(ct, cpu=1, memory_mb=512)
    assert a.status_code == 201, a.text
    for more, text in (({"cpu": 1.5}, "max_container_vcpus"), ({"memory_mb": 600}, "max_container_ram_mb")):
        n = len(ct.calls)
        r = mk(ct, "b", **more)
        assert r.status_code == 413 and text in r.json()["detail"] and not [x for x in ct.calls[n:] if x[0] == "POST"]
    assert ct.patch(f"/containers/{a.json()['id']}", json={"cpu": 2.5}).status_code == 413
    assert ct.patch(f"/containers/{a.json()['id']}", json={"cpu": 2}).status_code == 200
    limits.update(max_container_vcpus=9)
    assert mk(ct, "b").status_code == 201 and mk(ct, "c").status_code == 413
    ct.delete(f"/containers/{a.json()['id']}")
    assert mk(ct, "c").status_code == 201      # what is being deleted does not count


def test_room_on_the_nodes(ct):  # noqa: F811
    beat(ct, "small", memory_mb=512)
    beat(ct, "large", memory_mb=2048)
    a = mk(ct, "a", memory_mb=1024).json()
    assert a["host"] == "large"
    assert mk(ct, "b", memory_mb=512).json()["host"] == "large"      # 1024 free there, 512 here
    assert mk(ct, "c", memory_mb=512).json()["host"] in ("small", "large")
    assert mk(ct, "d", memory_mb=512).status_code == 201
    r = mk(ct, "e", memory_mb=512)
    assert r.status_code == 409 and "memory" in r.json()["detail"]
    assert ct.patch(f"/containers/{a['id']}", json={"memory_mb": 2000}).status_code == 409
    assert ct.patch(f"/containers/{a['id']}", json={"memory_mb": 512}).status_code == 200


def test_a_node_that_is_away(ct):  # noqa: F811
    beat(ct)
    c = mk(ct).json()
    ct.post("/internal/ct-agent/node1/report", json={"containers": {c["id"]: {"state": "running"}}})
    url = f"/containers/{c['id']}"
    away(minutes=2)
    assert ct.get(url).json()["status"] == ct.get("/containers").json()["items"][0]["status"] == "unknown"
    assert ct.get("/internal/containers").json()["items"][0]["status"] == "running"      # billing goes on as before
    assert ct.delete(url, params={"force": True}).status_code == 409
    away(minutes=6)
    assert ct.delete(url).status_code == 202 and ct.get(url).json()["status"] == "deleting"
    assert ct.delete(url, params={"force": True}).status_code == 202
    assert ct.get(url).status_code == 404 and ("DELETE", "/ports/port1", None) in ct.calls
    assert beat(ct) == []


# ---- the node ----

def test_a_job_runs_once(node):  # noqa: F811
    node.exits = {"job": 0, "try": 1, "well": 0}
    node.add("job", restart_policy="no")
    node.add("try", restart_policy="on-failure")
    node.add("well", restart_policy="on-failure")
    for _ in range(20):
        node.tick()
        node.time += 20
    starts = {c: len([x for x in node.did("docker start") if x.endswith(f"ct-{c}")]) for c in node.want}
    assert starts["job"] == starts["well"] == 1 and starts["try"] > 2
    assert node.reports[-1]["job"] == {"state": "stopped", "error": None, "exit_code": 0, "logs": "log", "restarted": False}
    node.want["job"]["status"] = "creating"      # the user starts it again
    node.tick(4)
    assert len([x for x in node.did("docker start") if x.endswith("ct-job")]) == 2


def test_a_job_that_was_never_started_is_started_by_the_next_worker(node):  # noqa: F811
    node.add("job", restart_policy="no")
    node.have["job"] = ["created", 0]
    node.tick(2)
    assert node.reports[-1]["job"]["state"] == "running"


def test_new_limits_without_a_restart(node):  # noqa: F811
    node.add("web")
    node.tick(3)
    assert node.did("docker update") == []
    node.want["web"].update(cpu=1.5, memory_mb=512)
    node.tick(3)
    assert node.did("docker update") == ["docker update --cpus 1.5 --memory 512m --memory-swap 1024m ct-web"]
    assert len(node.did("docker start")) == 1
    node.want["web"].update(memory_mb=64)
    node.nope = "docker update"
    node.tick(4)
    assert len(node.did("docker update")) == 2 and node.reports[-1]["web"]["state"] == "running" and "limits" in node.reports[-1]["web"]["error"]


def test_one_that_nobody_knows_is_stopped_and_kept(node):  # noqa: F811
    node.add("web")
    node.tick(2)
    node.have[GHOST] = ["running", 0]
    node.tick(3)
    assert node.did("docker stop") == ["docker stop -t 10 ct-" + GHOST] and GHOST in node.have and node.did("docker rm") == []
    assert "ip netns del ct01234567" in node.cmds


def test_the_node_says_how_much_memory_it_gives(node, monkeypatch, tmp_path):  # noqa: F811
    from services.container_worker.app import main as w
    f = tmp_path / "meminfo"
    f.write_text("MemTotal:       16000000 kB\nMemFree: 1 kB\n")
    monkeypatch.setattr(w, "MEMINFO", f)
    monkeypatch.delenv("CONTAINER_MEMORY_MB", raising=False)
    assert w.memory_mb() == 7812
    monkeypatch.setenv("CONTAINER_MEMORY_MB", "1000")
    assert w.memory_mb() == 1000


def test_every_route_has_a_policy_action(ct, monkeypatch):  # noqa: F811
    from tests.gates import route_actions
    from shared import policy
    assert set(route_actions(m().app).values()) == {f"container:container:{a}" for a in ("create", "list", "show", "update", "delete", "start", "stop", "restart", "logs", "exec")} | {
        f"container:registry:{a}" for a in ("create", "list", "show", "update", "delete")}
    assert all(policy.DEFAULT_RULES[a] == "@" for a in route_actions(m().app).values())


def test_events(ct, monkeypatch):  # noqa: F811
    sent = []
    monkeypatch.setattr(m(), "publish_event", lambda kind, payload: sent.append((kind, payload)))
    beat(ct)
    ct.who.update(sub="alice")
    c = mk(ct).json()
    assert sent == [("container.create", {"container_id": c["id"], "name": "web", "image": BODY["image"], "host": "node1", "project_id": "p1", "user_id": "alice", "actor_project_id": "p1"})]
    bad = {"containers": {c["id"]: {"state": "error", "error": "no such image"}}}
    for _ in range(3):
        ct.post("/internal/ct-agent/node1/report", json=bad)
    assert [k for k, _ in sent] == ["container.create", "container.error"] and sent[1][1]["reason"] == "no such image" and "user_id" not in sent[1][1]
    ct.delete(f"/containers/{c['id']}")
    assert len(sent) == 2
    ct.post("/internal/ct-agent/node1/report", json={"containers": {c["id"]: {"state": "deleted"}}})
    assert [k for k, _ in sent] == ["container.create", "container.error", "container.delete"]
    c = mk(ct).json()
    away(minutes=6)
    ct.delete(f"/containers/{c['id']}", params={"force": True})
    assert [k for k, _ in sent][3:] == ["container.create", "container.delete"]


@pytest.mark.parametrize("limits, detail", [({"max_containers": 1}, "max_containers"), ({}, "memory")])
def test_what_another_request_takes_while_the_port_is_made(ct, monkeypatch, limits, detail):  # noqa: F811
    """The port takes a second. Who comes in between has the last place, or the last memory of the node; this one gives its port back."""
    beat(ct, memory_mb=128)
    api, net, locks = m(), m()._net, []

    class R:
        raise_for_status = staticmethod(lambda: None)
        json = staticmethod(lambda: limits)
    monkeypatch.setattr(api.requests, "get", lambda *a, **k: R)
    monkeypatch.setattr(api, "lock_domain", lambda db, key: locks.append(key), raising=False)

    def slow(method, path, **kw):
        if (method, path) == ("POST", "/ports"):
            assert not locks      # nobody waits for the port of somebody else
            with api.SessionLocal() as s:
                s.add(api.Container(name="first", project_id="p1" if limits else "p2", image="i", cpu=0.1, memory_mb=128, network_id="n", subnet_id="s", port_id="p0",
                                    port_name="p0", ip="10.0.0.9", mac="m", prefix=24, data_path="/data", host="node1"))
                s.commit()
        return net(method, path, **kw)
    monkeypatch.setattr(api, "_net", slow)
    r = mk(ct)
    assert r.status_code in (409, 413) and detail in r.json()["detail"], r.text
    assert locks == ["container:p1", "container:node:node1"][:1 if limits else 2] and ("DELETE", "/ports/port1") in [x[:2] for x in ct.calls]
    assert [c["name"] for c in ct.get("/containers").json()["items"]] == (["first"] if limits else [])


def test_a_container_is_found_by_its_name_in_ones_own_project(ct):  # noqa: F811
    beat(ct)
    cid = mk(ct).json()["id"]
    assert ct.get("/containers/web").json()["id"] == cid
    ct.who.update(project_id="p2", role="member")
    assert ct.get("/containers/web").status_code == 404
    assert ct.post("/containers/web/stop").status_code == 404
