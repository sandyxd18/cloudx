"""The 61 project-user actions gate their routes, and a project rule stored in auth-api narrows them in the services."""
import json
from datetime import datetime, timedelta, timezone

import pytest
import requests
from types import SimpleNamespace
from fastapi.testclient import TestClient
from jose import jwt

from shared import auth_middleware, policy, project_policy
from tests.gates import route_actions
from tests.stack import fresh_service


def test_every_project_user_action_gates_a_route_of_compute_block_store_image_or_networking(monkeypatch, tmp_path):
    monkeypatch.setenv("VOLUME_STORE_PATH", str(tmp_path / "volumes"))
    found = {}
    for name in ("compute", "block_store", "networking", "image"):
        app = fresh_service(name, monkeypatch, tmp_path).app
        found.update({k: a for k, a in route_actions(app).items() if policy.DEFAULT_RULES[a] == "@"})
    # placement:usage:list and the key-manager, object-store, messaging and event actions belong to other services: tests/placement/test_read_policy.py, tests/key_manager/test_policy.py, tests/object_store/test_policy_gates.py, tests/messaging/test_access.py, tests/load_balancer/test_access.py, tests/event/test_event_log.py, tests/billing/test_policy_gates.py, tests/database/test_quota_policy_events.py, tests/orchestration/test_scaling_changes.py, tests/shared/test_policy_coverage.py
    elsewhere = {"placement:usage:list"} | {a for a in policy._PROJECT_USER_ACTIONS if a.startswith(("key-manager:", "object-store:", "messaging:", "load-balancer:", "event:", "telemetry:", "billing:", "dns:", "file-store:", "container:", "reservation:", "k8s:", "database:", "ha:", "scaling-group:"))}
    assert set(found.values()) == set(policy._PROJECT_USER_ACTIONS) - elsewhere
    assert found[("POST", "/servers")] == "compute:server:create"
    assert found[("DELETE", "/networks/{ref}")] == "networking:network:delete"
    assert found[("POST", "/keypairs/import")] == "compute:keypair:create"


def claims(project="p1", role="member", **extra):
    return {"sub": "u1", "username": "u1", "project_id": project, "role": role, "roles": [role], "scope_type": "project",
            "domain_id": "default", "domain_admin": False, **extra}


def token(**kw):
    body = {**claims(**kw), "exp": datetime.now(timezone.utc) + timedelta(hours=1)}
    return {"X-Auth-Token": jwt.encode(body, auth_middleware.SECRET_KEY, algorithm=auth_middleware.ALGORITHM)}


class Resp:
    status_code = 200

    def __init__(self, rules):
        self.rules = rules

    def json(self):
        return {"rules": self.rules}


@pytest.fixture
def networking_with_rules(monkeypatch, tmp_path):
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    monkeypatch.setenv("INTERNAL_TOKEN", "svc")
    monkeypatch.setenv("PROJECT_POLICY_CHECK", "true")
    rules = {"p1": {}}
    asked = []

    def get(url, headers=None, timeout=None):
        project = url.rsplit("/", 2)[-2]
        asked.append((project, headers))
        return Resp(rules.get(project, {}))
    # only shared.project_policy's view of `requests` is replaced: the service's other calls are not answered by it
    monkeypatch.setattr(project_policy, "requests", SimpleNamespace(get=get, RequestException=requests.RequestException))
    project_policy.reset()
    s = fresh_service("networking", monkeypatch, tmp_path)
    s.client = TestClient(s.app, raise_server_exceptions=False)
    s.rules, s.asked = rules, asked
    return s


def test_a_project_rule_refuses_what_the_default_allows(networking_with_rules):
    s = networking_with_rules
    s.rules["p1"] = {"networking:network:create": "role:admin"}
    r = s.client.post("/networks", json={"name": "n1"}, headers=token())
    assert r.status_code == 403 and "networking:network:create" in r.text
    assert s.asked[0] == ("p1", {"X-Internal-Token": "svc"})
    assert s.client.post("/networks", json={"name": "n1"}, headers=token(role="admin")).status_code not in (401, 403)   # past the gate (no OVN here)


def test_other_projects_and_other_actions_are_untouched(networking_with_rules):
    s = networking_with_rules
    s.rules["p1"] = {"networking:router:create": "!"}
    assert s.client.post("/networks", json={"name": "n1"}, headers=token()).status_code not in (401, 403)   # past the gate (no OVN here)
    s.rules["p2"] = {"networking:network:create": "!"}
    assert s.client.post("/networks", json={"name": "n2"}, headers=token(project="p3")).status_code not in (401, 403)   # past the gate (no OVN here)


def test_a_service_acting_for_a_user_meets_the_user_project_rules(networking_with_rules):
    s = networking_with_rules
    s.rules["p1"] = {"networking:security-group:create": "!"}
    headers = {"X-Internal-Token": "svc", "X-Caller-Claims": json.dumps(claims())}
    r = s.client.post("/security-groups", json={"name": "sg"}, headers=headers)
    assert r.status_code == 403, r.text
    assert s.client.post("/security-groups", json={"name": "sg"}, headers={"X-Internal-Token": "svc"}).status_code not in (401, 403)   # past the gate (no OVN here)
