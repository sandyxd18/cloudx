"""Whose queues a caller reaches, and the policy actions."""
import time

import pytest

from shared import domain
from tests.gates import route_actions

ACTIONS = {
    ("PUT", "/queues/{ref}"): "messaging:queue:create",
    ("GET", "/queues"): "messaging:queue:list",
    ("GET", "/usage"): "messaging:queue:list",
    ("GET", "/queues/{ref}"): "messaging:queue:show",
    ("GET", "/queues/{ref}/stats"): "messaging:queue:show",
    ("PATCH", "/queues/{ref}"): "messaging:queue:update",
    ("DELETE", "/queues/{ref}"): "messaging:queue:delete",
    ("POST", "/queues/{ref}/messages"): "messaging:message:post",
    ("GET", "/queues/{ref}/messages"): "messaging:message:list",
    ("GET", "/queues/{ref}/messages/{message_id}"): "messaging:message:show",
    ("DELETE", "/queues/{ref}/messages"): "messaging:message:delete",
    ("DELETE", "/queues/{ref}/messages/{message_id}"): "messaging:message:delete",
    ("POST", "/queues/{ref}/pop"): "messaging:message:pop",
    ("POST", "/queues/{ref}/purge"): "messaging:message:purge",
    ("POST", "/queues/{ref}/claims"): "messaging:claim:create",
    ("GET", "/queues/{ref}/claims/{claim_id}"): "messaging:claim:show",
    ("PATCH", "/queues/{ref}/claims/{claim_id}"): "messaging:claim:renew",
    ("DELETE", "/queues/{ref}/claims/{claim_id}"): "messaging:claim:release",
    ("PUT", "/topics/{ref}"): "messaging:topic:create",
    ("GET", "/topics"): "messaging:topic:list",
    ("GET", "/topics/{ref}"): "messaging:topic:show",
    ("PATCH", "/topics/{ref}"): "messaging:topic:update",
    ("DELETE", "/topics/{ref}"): "messaging:topic:delete",
    ("POST", "/topics/{ref}/messages"): "messaging:topic:publish",
    ("POST", "/topics/{ref}/subscriptions"): "messaging:subscription:create",
    ("GET", "/topics/{ref}/subscriptions"): "messaging:subscription:list",
    ("GET", "/topics/{ref}/subscriptions/{subscription_id}"): "messaging:subscription:show",
    ("PATCH", "/topics/{ref}/subscriptions/{subscription_id}"): "messaging:subscription:update",
    ("DELETE", "/topics/{ref}/subscriptions/{subscription_id}"): "messaging:subscription:delete",
    ("GET", "/topics/{ref}/subscriptions/{subscription_id}/deliveries"): "messaging:delivery:list",
}


def test_every_route_has_an_action(mq):
    assert route_actions(mq.m.main.app) == ACTIONS


def test_a_rule_closes_a_route(mq, monkeypatch, tmp_path):
    from shared import policy
    f = tmp_path / "policy.yaml"
    f.write_text('"messaging:message:purge": "role:admin"\n')
    monkeypatch.setenv("CLOUDX_POLICY_FILE", str(f))
    policy.reset()
    try:
        mq.queue()
        assert mq.post("/queues/jobs/purge").status_code == 403
        assert mq.push("a").status_code == 201
    finally:
        policy.reset()


def test_projects_do_not_see_each_other(mq):
    q = mq.queue()
    mq.push("a")
    mq.who["project_id"] = "p2"
    for ref in ("jobs", q["id"]):
        assert mq.get(f"/queues/{ref}").status_code == 404
        assert mq.get(f"/queues/{ref}/messages").status_code == 404
        assert mq.post(f"/queues/{ref}/purge").status_code == 404
        assert mq.delete(f"/queues/{ref}").status_code == 404
    assert mq.get("/queues").json()["items"] == []
    mq.queue()                                                    # the same name, another queue
    assert mq.bodies() == []
    mq.who["project_id"] = "p1"
    assert mq.bodies() == ["a"]
    assert mq.delete("/queues/jobs").status_code == 204
    assert mq.get("/queues/jobs/stats").status_code == 404


def test_an_admin_opens_the_queue_of_another_project_by_id(mq):
    q = mq.queue()
    mq.push("a")
    mq.who = {"project_id": "p9", "role": "admin"}
    assert [i["id"] for i in mq.get("/queues").json()["items"]] == [q["id"]]
    assert mq.get(f"/queues/{q['id']}/messages").json()["items"][0]["body"] == "a"
    assert mq.get("/queues/jobs").status_code == 404                # by name only its own


def test_a_name_that_is_the_id_of_another_queue_is_the_own_queue(mq):
    first = mq.queue()
    mq.queue(first["id"], description="named like an id")
    assert mq.get(f"/queues/{first['id']}").json()["description"] == "named like an id"


def test_a_domain_token_works_in_its_projects(mq, monkeypatch):
    monkeypatch.setitem(domain._cache, "d1", (time.monotonic() + 600, ["p1", "p2"]))
    a = mq.queue()
    mq.who["project_id"] = "p2"
    mq.queue("other")
    mq.who["project_id"] = "p3"
    c = mq.queue("third")
    for role in ("member", "admin"):
        mq.who = {"project_id": "", "role": role, "domain_admin": True, "scope_type": "domain", "domain_id": "d1"}
        assert {i["name"] for i in mq.get("/queues").json()["items"]} == {"jobs", "other"}
        assert mq.get("/queues/jobs").json()["id"] == a["id"]
        assert mq.get(f"/queues/{c['id']}").status_code == 404
        assert mq.put("/queues/new").status_code == 403              # which project would it belong to?
    mq.who = {"project_id": "p2", "role": "member"}
    mq.queue()
    mq.who = {"project_id": "", "role": "member", "domain_admin": True, "scope_type": "domain", "domain_id": "d1"}
    assert mq.get("/queues/jobs").status_code == 409 and mq.get(f"/queues/{a['id']}").status_code == 200


@pytest.mark.parametrize("role", ["admin", "member"])
def test_a_token_without_a_project_makes_no_queue(mq, role):
    mq.who = {"project_id": "", "role": role, "scope_type": "system"}
    assert mq.put("/queues/x").status_code == 403


def test_topics_of_projects_are_apart(mq):
    t = mq.topic()
    theirs = mq.queue("jobs")
    s = mq.subscribe(queue="jobs")
    mq.who["project_id"] = "p2"
    for ref in ("news", t["id"]):
        for method, path in (("GET", ""), ("PATCH", ""), ("DELETE", ""), ("POST", "/messages"), ("GET", "/subscriptions"), ("POST", "/subscriptions"),
                             ("GET", f"/subscriptions/{s['id']}"), ("DELETE", f"/subscriptions/{s['id']}"), ("GET", f"/subscriptions/{s['id']}/deliveries")):
            json = {"messages": [{"body": 1}]} if path == "/messages" else {"queue": "jobs"} if method == "POST" else {"description": "x"}
            assert mq.request(method, f"/topics/{ref}{path}", json=json).status_code == 404, (method, path)
    assert mq.get("/topics").json()["items"] == []
    mq.topic()
    assert mq.post("/topics/news/subscriptions", json={"queue": theirs["id"]}).status_code == 404
    mq.who = {"project_id": "p2", "role": "admin"}
    assert mq.post("/topics/news/subscriptions", json={"queue": theirs["id"]}).status_code == 404    # also not for an admin
    assert mq.get(f"/topics/{t['id']}").json()["project_id"] == "p1"


def test_a_service_publishes_for_a_project(mq, monkeypatch):
    from shared.auth_middleware import require_auth
    from shared.internal import on_behalf_headers
    monkeypatch.setenv("INTERNAL_TOKEN", "service-token")
    mq.topic()
    mq.queue()
    mq.subscribe(queue="jobs")
    mq.m.main.app.dependency_overrides.pop(require_auth)
    alarm = lambda project: on_behalf_headers({"sub": "alarm", "role": "member", "roles": ["member"], "project_id": project, "scope_type": "project"})   # noqa: E731
    say = lambda headers: mq.post("/topics/news/messages", json={"messages": [{"body": {"state": "alarm"}}]}, headers=headers).status_code   # noqa: E731
    assert (say(alarm("p1")), say(alarm("p2")), say({})) == (201, 404, 401)
    assert mq.get("/topics/news", headers=alarm("p1")).json()["name"] == "news" and mq.get("/topics", headers=alarm("p1")).status_code == 401
    mq.m.main.app.dependency_overrides[require_auth] = lambda: mq.who
    assert mq.bodies() == [{"state": "alarm"}]
