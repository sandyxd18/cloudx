"""Scaling that an alarm asks for: orchestration-api takes the request, orchestration-worker does it."""
from datetime import datetime, timedelta, timezone

import pytest
from services.orchestration_worker.app import main as w

from tests.orchestration.test_history_internal import MEMBER, TOKEN, env, event  # noqa: F401

INTERNAL = {"X-Internal-Token": TOKEN}


def ask(env, action="scale_out", project="p1", group="g1", **kw):  # noqa: F811
    return env.client.post(f"/internal/scaling-groups/{group}/scale", json={"project_id": project, "action": action, "reason": "Alarm hot"}, **{"headers": INTERNAL, **kw})


def listed(env):  # noqa: F811
    return env.client.get("/scaling-groups?active_only=true", headers=INTERNAL).json()[0]


def test_a_request_waits_until_the_worker_did_it(env):  # noqa: F811
    assert ask(env).status_code == 202
    assert (listed(env)["requested_action"], listed(env)["requested_reason"]) == ("scale_out", "Alarm hot") and listed(env)["requested_at"]
    r = ask(env)
    assert r.status_code == 409 and "already" in r.json()["detail"]
    env.client.post("/scaling-groups/g1/history", json=event(), headers=INTERNAL)
    assert listed(env)["requested_action"] is None and listed(env)["last_scale_out_at"]
    r = ask(env)
    assert r.status_code == 409 and "300 s" in r.json()["detail"]       # the cooldown


def test_a_request_that_nobody_did_is_replaced(env):  # noqa: F811
    ask(env)
    with env.m.SessionLocal() as db:
        db.get(env.m.ScalingGroup, "g1").requested_at = datetime.now(timezone.utc) - timedelta(seconds=env.m.REQUEST_LIVES + 1)
        db.commit()
    assert ask(env).status_code == 202


def test_limits(env):  # noqa: F811
    r = ask(env, "scale_in")
    assert r.status_code == 409 and "minimum" in r.json()["detail"]
    assert env.client.patch("/scaling-groups/g1", json={"max_instances": 1}).status_code == 200
    r = ask(env)
    assert r.status_code == 409 and "maximum" in r.json()["detail"]


def test_who_may_ask(env):  # noqa: F811
    assert ask(env, project="p2").status_code == 404 and ask(env, group="nope").status_code == 404
    assert ask(env, action="explode").status_code == 422
    env.as_(MEMBER)
    assert ask(env, headers={}).status_code == 403
    assert listed(env)["requested_action"] is None


def test_a_group_without_a_cpu_target(env):  # noqa: F811
    body = {"name": "g", "image_id": "i", "flavor_id": "f", "network_id": "n"}
    assert env.client.post("/scaling-groups", json=body).json()["target_cpu_percent"] == 70
    g = env.client.post("/scaling-groups", json={**body, "target_cpu_percent": None}).json()
    assert g["target_cpu_percent"] is None
    change = lambda **c: env.client.patch(f"/scaling-groups/{g['id']}", json=c).json()["target_cpu_percent"]   # noqa: E731
    assert (change(target_cpu_percent=50), change(name="x"), change(target_cpu_percent=None)) == (50, 50, None)


# ── the worker ───────────────────────────────────────────────────────────────

GROUP = {"id": "g1", "name": "web", "project_id": "p1", "flavor_id": "f", "image_id": "i", "network_id": "n", "target_cpu_percent": None, "cooldown_seconds": 300,
         "scale_in_cooldown_seconds": 600, "min_instances": 1, "max_instances": 3, "load_balancer_pool_id": None, "last_scale_out_at": None, "last_scale_in_at": None,
         "requested_action": None, "requested_at": None, "requested_reason": None}


@pytest.fixture
def did(monkeypatch):
    got = []
    monkeypatch.setattr(w, "_peers_resolvable", lambda peers: True)
    monkeypatch.setattr(w, "_get_group_instances", lambda gid: [{"status": "active", "server_id": f"s{n}", "created_at": str(n)} for n in range(2)])
    monkeypatch.setattr(w, "_get_instance_avg_cpu", lambda ids: 95.0)
    monkeypatch.setattr(w, "_spawn_server", lambda g, name: got.append("spawn") or {"id": "new"})
    monkeypatch.setattr(w, "_terminate_server", lambda sid, g: got.append(f"terminate {sid}") or True)
    monkeypatch.setattr(w, "_record_history", lambda gid, action, reason, sid, *a: got.append((action, reason, sid)) or True)
    return got


def when(seconds):
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


@pytest.mark.parametrize("action, expected", [
    ("scale_out", ["spawn", ("scale_out", "Alarm hot", "new")]), ("scale_in", ["terminate s1", ("scale_in", "Alarm hot", "s1")])])
def test_the_worker_does_what_is_asked(did, action, expected):
    w._check_group({**GROUP, "requested_action": action, "requested_at": when(5), "requested_reason": "Alarm hot"})
    assert did == expected


def test_without_a_target_and_a_request_nothing_happens(did):
    w._check_group(GROUP)
    w._check_group({**GROUP, "requested_action": "scale_out", "requested_at": when(400), "requested_reason": "too old"})
    assert did == []


def test_the_cooldown_holds_with_what_the_api_answers(env, did):  # noqa: F811
    env.client.patch("/scaling-groups/g1", json={"target_cpu_percent": 50})
    group = listed(env)
    w._check_group(group)
    assert did[0] == "spawn"
    env.client.post("/scaling-groups/g1/history", json=event(), headers=INTERNAL)
    did.clear()
    group = listed(env)
    w._check_group({**group, "last_scale_out_at": group["last_scale_out_at"].removesuffix("Z") + "Z"})   # sqlite knows no zone
    assert did == []
