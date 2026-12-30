"""Scaling that an alarm asks for, and what orchestration-worker makes of the CPU."""
from datetime import datetime, timedelta, timezone

import pytest
from services.orchestration_worker.app import main as w

from tests.orchestration.test_history_internal import MEMBER, TOKEN, env, event  # noqa: F401

INTERNAL = {"X-Internal-Token": TOKEN}


def ask(env, action="scale_out", project="p1", group="g1", **kw):  # noqa: F811
    return env.client.post(f"/internal/scaling-groups/{group}/scale", json={"project_id": project, "action": action, "reason": "Alarm hot"}, **{"headers": INTERNAL, **kw})


def listed(env):  # noqa: F811
    return env.client.get("/scaling-groups?active_only=true", headers=INTERNAL).json()[0]


def test_a_request_changes_the_number_and_begins_the_cooldown(env):  # noqa: F811
    assert ask(env).status_code == 202
    assert listed(env)["desired_instances"] == 2 and listed(env)["last_scale_out_at"]
    r = ask(env)
    assert r.status_code == 409 and "growing" in r.json()["detail"]
    env.client.post("/scaling-groups/g1/history", json=event(), headers=INTERNAL)   # it is there
    r = ask(env)
    assert r.status_code == 409 and "300 s" in r.json()["detail"]


def test_limits(env):  # noqa: F811
    r = ask(env, "scale_in")
    assert r.status_code == 409 and "min_instances" in r.json()["detail"]
    assert env.client.patch("/scaling-groups/g1", json={"max_instances": 1}).status_code == 200
    r = ask(env)
    assert r.status_code == 409 and "max_instances" in r.json()["detail"]


def test_who_may_ask(env):  # noqa: F811
    assert ask(env, project="p2").status_code == 404 and ask(env, group="nope").status_code == 404
    assert ask(env, action="explode").status_code == 422
    env.as_(MEMBER)
    assert ask(env, headers={}).status_code == 403
    assert listed(env)["desired_instances"] == 1


def test_a_group_without_a_cpu_target(env, monkeypatch):  # noqa: F811
    monkeypatch.setattr(env.m, "_things", lambda request, given: given)
    body = {"name": "g", "image_id": "i", "flavor_id": "f", "network_id": "n"}
    assert env.client.post("/scaling-groups", json=body).json()["target_cpu_percent"] == 70
    g = env.client.post("/scaling-groups", json={**body, "name": "h", "target_cpu_percent": None}).json()
    assert g["target_cpu_percent"] is None
    change = lambda **c: env.client.patch(f"/scaling-groups/{g['id']}", json=c).json()["target_cpu_percent"]   # noqa: E731
    assert (change(target_cpu_percent=50), change(name="x"), change(target_cpu_percent=None)) == (50, 50, None)


# ── the worker ───────────────────────────────────────────────────────────────

GROUP = {"id": "g1", "name": "web", "project_id": "p1", "target_cpu_percent": None, "cooldown_seconds": 300, "scale_in_cooldown_seconds": 600,
         "min_instances": 1, "max_instances": 3, "last_scale_out_at": None, "last_scale_in_at": None,
         "desired_instances": 2, "server_count": 2}
TWO = [{"status": "active", "server_id": f"s{n}"} for n in range(2)]


@pytest.fixture
def did(monkeypatch):
    got = []
    monkeypatch.setattr(w, "_get_instance_cpu", lambda ids: [95.0] * len(ids))
    monkeypatch.setattr(w, "_change", lambda g, action, reason, count, avg_cpu, amount=1: got.append((action, count)))
    return got


def when(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def test_without_a_target_nothing_happens(did):
    w._check_group(GROUP, TWO)
    assert did == []


@pytest.mark.parametrize("group, instances, cpu, expected", [
    ({}, TWO, [95, 95], "scale_out"), ({}, TWO, [95], "scale_out"), ({"max_instances": 2}, TWO, [95, 95], None), ({"last_scale_out_at": 10}, TWO, [95, 95], None),
    ({}, TWO, [2, 2], "scale_in"), ({}, TWO, [2], None), ({"min_instances": 2}, TWO, [2, 2], None), ({"last_scale_in_at": 10}, TWO, [2, 2], None),
    ({}, TWO, [40, 40], None), ({}, TWO, [], None), ({}, [], [], None), ({"desired_instances": 3}, TWO, [95, 95], None), ({"desired_instances": 3}, TWO, [2, 2], "scale_in"),
    ({"desired_instances": 1}, TWO, [2, 2], None), ({}, [{"status": "creating", "server_id": ""}], [95], None)])
def test_what_the_cpu_target_needs(did, monkeypatch, group, instances, cpu, expected):
    monkeypatch.setattr(w, "_get_instance_cpu", lambda ids: cpu)
    group = {k: when(v) if k.startswith("last_") else v for k, v in group.items()}   # now: the parameters are made long before the test runs
    w._check_group({**GROUP, "target_cpu_percent": 50, **group}, instances)
    assert [d[0] for d in did] == ([expected] if expected else [])


def test_the_cooldown_holds_with_what_the_api_answers(env, did, monkeypatch):  # noqa: F811
    monkeypatch.setattr(env.m.scaling, "tend", lambda *a: None)
    env.client.patch("/scaling-groups/g1", json={"target_cpu_percent": 50})
    with env.m.SessionLocal() as db:
        db.query(env.m.ScalingGroupInstance).update({"ready_at": datetime.now(timezone.utc)})
        db.commit()
    tended = lambda: env.client.post("/internal/scaling-groups/g1/tend", json={}, headers=INTERNAL).json()   # noqa: E731
    now = tended()
    w._check_group(now["group"], now["instances"])
    assert did[0][0] == "scale_out"
    env.client.post("/scaling-groups/g1/history", json=event(), headers=INTERNAL)
    did.clear()
    now = tended()
    w._check_group(now["group"], now["instances"])
    assert did == []


def test_a_group_whose_state_is_not_known_does_not_change(did, monkeypatch):
    class R:
        status_code, text = 503, "no"
    monkeypatch.setattr(w, "_get_scaling_groups", lambda: [{**GROUP, "target_cpu_percent": 50}])
    monkeypatch.setattr(w, "_peer", lambda s: "http://x")
    monkeypatch.setattr(w.requests, "post", lambda *a, **k: R())
    w.one_round()
    assert did == []
