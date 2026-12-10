"""mfa_required on a domain or a project: a user without a second factor gets a token that can only set one up."""
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from jose import jwt

from shared import auth_middleware
import pytest

from tests.auth.test_mfa import auth as _auth, enable, headers, login  # noqa: F401
from tests.stack import fresh_service


def held(a, user):
    """A token taken before any flag is set and kept: a later login of an admin without MFA is an enrolment login too."""
    cache = a.__dict__.setdefault("held", {})
    if user not in cache:
        cache[user] = headers(a, user)
    return cache[user]


@pytest.fixture
def auth(_auth):  # noqa: F811
    return _auth


def require_on_project(a, project="p1", value=True, by="adm"):
    r = a.client.put(f"/projects/{project}", json={"mfa_required": value}, headers=held(a, by))
    assert r.status_code == 200, r.text
    return r.json()


def require_on_domain(a, domain="default", value=True):
    r = a.client.patch(f"/v3/domains/{domain}", json={"mfa_required": value}, headers=held(a, "adm"))
    assert r.status_code == 200, r.text
    return r.json()


def claims(a, token):
    return a.tokens._decode_token(token)


def test_the_flag_is_shown_and_off_by_default(auth):
    assert auth.client.get("/projects/p1", headers=held(auth, "adm")).json()["mfa_required"] is False
    assert require_on_project(auth)["mfa_required"] is True
    assert require_on_domain(auth)["mfa_required"] is True


def test_without_the_flag_a_login_is_normal(auth):
    body = login(auth).json()
    assert "mfa_enrolment_required" not in body and "mfa_enrolment" not in claims(auth, body["token"])


def test_a_user_without_mfa_gets_an_enrolment_token(auth):
    require_on_project(auth)
    r = login(auth)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["mfa_enrolment_required"] is True and body["expires_in"] == 900
    c = claims(auth, body["token"])
    assert c["mfa_enrolment"] is True
    assert c["exp"] - c["iat"] <= 900


def test_the_domain_flag_covers_its_projects(auth):
    require_on_domain(auth)
    assert login(auth).json()["mfa_enrolment_required"] is True
    assert "mfa_enrolment_required" not in login(auth, "x1").json()   # d2 is not covered


def test_a_domain_scoped_login_follows_the_domain_flag(auth):
    require_on_domain(auth, "d2")
    body = login(auth, "x1", scope={"domain": "d2"}).json()
    assert body["mfa_enrolment_required"] is True


def test_the_enrolment_token_only_sets_up_mfa(auth):
    require_on_project(auth)
    h = headers(auth)
    assert auth.client.get("/auth/mfa", headers=h).status_code == 200
    for method, path in (("get", "/projects"), ("get", "/users"), ("post", "/v3/OS-TRUST/trusts"), ("get", "/policy")):
        r = auth.client.request(method.upper(), path, headers=h, json={})
        assert r.status_code == 403 and "set up a second factor" in r.text, (path, r.status_code, r.text)
    assert auth.client.delete("/auth/tokens/current", headers=h).status_code == 204


def test_after_enrolling_the_next_login_asks_for_the_code(auth):
    require_on_project(auth)
    codes = enable(auth)   # with the enrolment token
    assert login(auth).status_code == 401
    body = login(auth, totp=codes[0]).json()
    assert "mfa_enrolment_required" not in body
    assert auth.client.get("/projects", headers={"X-Auth-Token": body["token"]}).status_code == 200


def test_switching_into_a_project_that_requires_mfa_is_refused_without_it(auth):
    held(auth, "adm")
    with auth.db.SessionLocal() as db:
        db.add(auth.models.Project(id="p2", name="p-two", domain_id="default"))
        db.add(auth.models.RoleAssignment(user_id="u1", project_id="p2", role="member"))
        db.commit()
    require_on_project(auth, "p2")
    r = auth.client.post("/session/switch-project", json={"project_id": "p2"}, headers=headers(auth))
    assert r.status_code == 403 and "second factor" in r.text


def test_the_last_factor_cannot_be_switched_off_where_it_is_required(auth):
    held(auth, "adm")
    codes = enable(auth)
    require_on_project(auth)
    h = {"X-Auth-Token": login(auth, totp=codes[0]).json()["token"]}
    r = auth.client.post("/auth/mfa/totp/disable", json={"code": codes[1]}, headers=h)
    assert r.status_code == 409 and "required" in r.text
    require_on_project(auth, value=False)
    assert auth.client.post("/auth/mfa/totp/disable", json={"code": codes[2]}, headers=h).status_code == 204


def test_a_domain_admin_sets_the_flag_on_its_projects_only(auth):
    h = held(auth, "x1")
    assert auth.client.put("/projects/pd2", json={"mfa_required": True}, headers=h).status_code == 200
    assert auth.client.put("/projects/p1", json={"mfa_required": True}, headers=h).status_code == 404
    assert auth.client.patch("/v3/domains/d2", json={"mfa_required": True}, headers=h).status_code == 403


def test_whoever_sets_the_flag_without_mfa_gets_an_enrolment_login_next(auth):
    require_on_project(auth)
    assert login(auth, "adm").json()["mfa_enrolment_required"] is True


def test_other_services_refuse_an_enrolment_token(monkeypatch, tmp_path):
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    s = fresh_service("networking", monkeypatch, tmp_path)
    body = {"sub": "u1", "username": "u1", "project_id": "p1", "role": "member", "roles": ["member"], "scope_type": "project",
            "domain_id": "default", "mfa_enrolment": True, "exp": datetime.now(timezone.utc) + timedelta(minutes=10)}
    t = jwt.encode(body, auth_middleware.SECRET_KEY, algorithm=auth_middleware.ALGORITHM)
    r = TestClient(s.app).get("/networks", headers={"X-Auth-Token": t})
    assert r.status_code == 403 and "second factor" in r.text
