"""Per-project policy rules in auth-api: who may set them, what is accepted, and that they narrow auth-api's own gates."""
import pytest
from fastapi.testclient import TestClient

from tests.stack import fresh_service

ACTION = "compute:server:create"


@pytest.fixture
def auth(monkeypatch, tmp_path):
    monkeypatch.setenv("INTERNAL_TOKEN", "svc")
    a = fresh_service("auth", monkeypatch, tmp_path)
    pw = a.tokens._hash_password("pw")
    with a.db.SessionLocal() as db:
        m = a.models
        db.add_all([m.Domain(id="default", name="Default"), m.Domain(id="d2", name="two")])
        db.flush()
        db.add_all([
            m.Project(id="p1", name="p-one", domain_id="default"),
            m.Project(id="p2", name="p-two", domain_id="default"),
            m.Project(id="pd2", name="p-d2", domain_id="d2"),
        ])
        db.flush()
        db.add_all([
            m.User(id="adm", username="adm", email="a@x", password_hash=pw, project_id="p1", domain_id="default", role="admin"),
            m.User(id="u1", username="u1", email="u1@x", password_hash=pw, project_id="p1", domain_id="default"),
            m.User(id="dadm", username="dadm", email="d@x", password_hash=pw, project_id="p1", domain_id="default", is_domain_admin=True),
            m.User(id="x1", username="x1", email="x1@x", password_hash=pw, project_id="pd2", domain_id="d2"),
        ])
        db.commit()
    a.client = TestClient(a.app)
    return a


def login(auth, username):
    r = auth.client.post("/auth/tokens", json={"username": username, "password": "pw"})
    assert r.status_code == 201, r.text
    return {"X-Auth-Token": r.json()["token"]}


def put(auth, who, project, action, rule):
    return auth.client.put(f"/projects/{project}/policy/{action}", json={"rule": rule}, headers=login(auth, who))


def internal(auth, project):
    return auth.client.get(f"/internal/projects/{project}/policy", headers={"X-Internal-Token": "svc"})


def test_admin_sets_lists_and_removes_a_rule(auth):
    r = put(auth, "adm", "p1", ACTION, "role:admin")
    assert r.status_code == 200, r.text
    assert r.json() == {"project_id": "p1", "action": ACTION, "rule": "role:admin"}
    listed = auth.client.get("/projects/p1/policy", headers=login(auth, "adm"))
    assert listed.json() == {"project_id": "p1", "rules": {ACTION: "role:admin"}}
    assert internal(auth, "p1").json() == {"rules": {ACTION: "role:admin"}}
    assert put(auth, "adm", "p1", ACTION, "!").json()["rule"] == "!"            # replaced
    assert auth.client.delete(f"/projects/p1/policy/{ACTION}", headers=login(auth, "adm")).status_code == 204
    assert internal(auth, "p1").json() == {"rules": {}}
    assert auth.client.delete(f"/projects/p1/policy/{ACTION}", headers=login(auth, "adm")).status_code == 404


def test_a_project_is_found_by_name_too(auth):
    assert put(auth, "adm", "p-one", ACTION, "!").json()["project_id"] == "p1"


@pytest.mark.parametrize("action,rule", [
    (ACTION, "rule:admin_only"),
    (ACTION, "role:"),
    ("compute:no-such", "@"),
    ("identity:project-policy:set", "!"),
])
def test_bad_rules_are_400(auth, action, rule):
    r = put(auth, "adm", "p1", action, rule)
    assert r.status_code == 400, r.text
    assert internal(auth, "p1").json() == {"rules": {}}


def test_a_rule_longer_than_2000_characters_is_refused(auth):
    assert put(auth, "adm", "p1", ACTION, "x" * 2001).status_code == 422


def test_a_member_cannot_set_but_can_read_its_own_project(auth):
    assert put(auth, "u1", "p1", ACTION, "!").status_code == 403
    assert auth.client.get("/projects/p1/policy", headers=login(auth, "u1")).status_code == 200
    assert auth.client.get("/projects/p2/policy", headers=login(auth, "u1")).status_code == 404


def test_a_domain_admin_sets_rules_in_its_domain_only(auth):
    assert put(auth, "dadm", "p2", ACTION, "!").status_code == 200
    assert put(auth, "dadm", "pd2", ACTION, "!").status_code == 404
    assert auth.client.get("/projects/pd2/policy", headers=login(auth, "dadm")).status_code == 404
    assert internal(auth, "pd2").json() == {"rules": {}}


def test_the_internal_route_needs_the_internal_token(auth):
    assert auth.client.get("/internal/projects/p1/policy").status_code in (401, 403)
    assert auth.client.get("/internal/projects/p1/policy", headers=login(auth, "u1")).status_code == 403


def test_an_unknown_project_has_no_rules_on_the_internal_route(auth):
    assert internal(auth, "nope").json() == {"rules": {}}


def test_deleting_the_project_deletes_its_rules(auth):
    put(auth, "adm", "p2", ACTION, "!")
    assert auth.client.delete("/projects/p2", headers=login(auth, "adm")).status_code == 204
    with auth.db.SessionLocal() as db:
        assert db.query(auth.models.ProjectPolicyRule).count() == 0


def test_a_project_rule_narrows_auth_api_own_gates(auth):
    body = {"username": "n1", "email": "n1@x", "password": "Passw0rd!long", "project_id": "p1", "role": "member"}
    put(auth, "adm", "p1", "identity:user:create", "role:admin")
    r = auth.client.post("/users", json=body, headers=login(auth, "dadm"))   # domain admin, token of p1
    assert r.status_code == 403 and "identity:user:create" in r.text
    r = auth.client.post("/policy/enforce", json={"action": "identity:user:create"}, headers=login(auth, "dadm"))
    assert r.json()["allowed"] is False
    assert auth.client.post("/users", json=body, headers=login(auth, "adm")).status_code == 201
