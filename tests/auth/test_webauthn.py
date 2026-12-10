"""Security keys (WebAuthn) as a second factor: registration, login, removal, and how they meet mfa_required."""
import pytest

from tests.auth.soft_authenticator import SoftAuthenticator
from tests.auth.test_mfa import auth as _auth, enable, headers, login  # noqa: F401
from tests.auth.test_mfa_required import held, require_on_project

ORIGIN = "https://localhost:8443"


@pytest.fixture
def auth(_auth, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AUTH_WEBAUTHN_RP_ID", "localhost")
    monkeypatch.setenv("AUTH_WEBAUTHN_ORIGINS", f"{ORIGIN},https://cloud.example")
    return _auth


def register(a, h, key, name="yubi", origin=ORIGIN):
    r = a.client.post("/auth/mfa/webauthn/register/begin", headers=h)
    assert r.status_code == 200, r.text
    begin = r.json()
    return a.client.post("/auth/mfa/webauthn/register/finish", headers=h, json={
        "challenge_id": begin["challenge_id"], "name": name, "credential": key.create(begin["options"], origin)})


def key_login(a, key, user="u1", origin=ORIGIN, count=None, **extra):
    r = a.client.post("/auth/tokens/webauthn/begin", json={"username": user, "password": "pw", **extra})
    assert r.status_code == 200, r.text
    begin = r.json()
    return a.client.post("/auth/tokens/webauthn/finish", json={
        "challenge_id": begin["challenge_id"], "credential": key.get(begin["options"], origin, count)}), begin


def test_not_configured_is_503(_auth, monkeypatch):  # noqa: F811
    monkeypatch.delenv("AUTH_WEBAUTHN_RP_ID", raising=False)
    r = _auth.client.post("/auth/mfa/webauthn/register/begin", headers=headers(_auth))
    assert r.status_code == 503 and "auth_webauthn_rp_id" in r.text


def test_register_a_key_and_get_recovery_codes(auth):
    key = SoftAuthenticator()
    h = headers(auth)
    r = register(auth, h, key)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["name"] == "yubi" and len(body["recovery_codes"]) == 10
    listed = auth.client.get("/auth/mfa/webauthn/credentials", headers=h).json()["items"]
    assert [c["name"] for c in listed] == ["yubi"]
    assert auth.client.get("/auth/mfa", headers=h).json()["webauthn_credentials"] == 1


def test_a_second_key_gives_no_new_recovery_codes(auth):
    h = headers(auth)
    register(auth, h, SoftAuthenticator())
    assert "recovery_codes" not in register(auth, h, SoftAuthenticator(), name="spare").json()


def test_registration_options_name_the_rp_and_exclude_known_keys(auth):
    h = headers(auth)
    key = SoftAuthenticator()
    register(auth, h, key)
    options = auth.client.post("/auth/mfa/webauthn/register/begin", headers=h).json()["options"]
    assert options["rp"] == {"id": "localhost", "name": "CloudX"}
    assert [c["id"] for c in options["excludeCredentials"]] == [key.create({"challenge": "x"})["id"]]


@pytest.mark.parametrize("origin", ["https://evil.example", "http://localhost:8443"])
def test_a_foreign_origin_is_refused(auth, origin):
    r = register(auth, headers(auth), SoftAuthenticator(), origin=origin)
    assert r.status_code == 400, r.text


def test_a_challenge_works_once(auth):
    h = headers(auth)
    begin = auth.client.post("/auth/mfa/webauthn/register/begin", headers=h).json()
    key = SoftAuthenticator()
    body = {"challenge_id": begin["challenge_id"], "name": "k", "credential": key.create(begin["options"], ORIGIN)}
    assert auth.client.post("/auth/mfa/webauthn/register/finish", headers=h, json=body).status_code == 201
    assert auth.client.post("/auth/mfa/webauthn/register/finish", headers=h, json=body).status_code == 400


def test_a_challenge_of_another_user_is_refused(auth):
    begin = auth.client.post("/auth/mfa/webauthn/register/begin", headers=headers(auth, "u2")).json()
    body = {"challenge_id": begin["challenge_id"], "name": "k", "credential": SoftAuthenticator().create(begin["options"], ORIGIN)}
    assert auth.client.post("/auth/mfa/webauthn/register/finish", headers=headers(auth), json=body).status_code == 400


def test_with_a_key_the_password_alone_is_not_enough(auth):
    register(auth, headers(auth), SoftAuthenticator())
    r = login(auth)
    assert r.status_code == 401 and r.json()["detail"] == "mfa_required"
    assert "webauthn" in r.headers["X-Cloudx-MFA-Methods"]


def test_login_with_the_key(auth):
    key = SoftAuthenticator()
    register(auth, headers(auth), key)
    r, begin = key_login(auth, key, project="p1")
    assert r.status_code == 201, r.text
    assert r.json()["project"]["id"] == "p1"
    assert [c["id"] for c in begin["options"]["allowCredentials"]] == [key.create({"challenge": "x"})["id"]]
    assert auth.client.get("/projects", headers={"X-Auth-Token": r.json()["token"]}).status_code == 200


def test_login_begin_checks_the_password(auth):
    register(auth, headers(auth), SoftAuthenticator())
    r = auth.client.post("/auth/tokens/webauthn/begin", json={"username": "u1", "password": "nope"})
    assert r.status_code == 401


def test_login_begin_without_a_key_is_400(auth):
    r = auth.client.post("/auth/tokens/webauthn/begin", json={"username": "u1", "password": "pw"})
    assert r.status_code == 400


def test_a_login_challenge_works_once_and_a_replayed_counter_is_refused(auth):
    key = SoftAuthenticator()
    register(auth, headers(auth), key)
    r, begin = key_login(auth, key)
    assert r.status_code == 201
    again = auth.client.post("/auth/tokens/webauthn/finish", json={"challenge_id": begin["challenge_id"],
                                                                   "credential": key.get(begin["options"], ORIGIN)})
    assert again.status_code == 400
    r, _ = key_login(auth, key, count=1)   # the counter went back: a cloned key
    assert r.status_code == 400


def test_a_key_of_another_user_does_not_log_in(auth):
    mine, theirs = SoftAuthenticator(), SoftAuthenticator()
    register(auth, headers(auth), mine)
    register(auth, headers(auth, "u2"), theirs)
    r, _ = key_login(auth, theirs, user="u1")
    assert r.status_code == 400


def test_a_recovery_code_logs_in_a_key_only_user(auth):
    codes = register(auth, headers(auth), SoftAuthenticator()).json()["recovery_codes"]
    assert login(auth, totp=codes[0]).status_code == 201
    assert login(auth, totp="123456").status_code == 401


def test_the_enrolment_token_can_register_a_key_and_then_the_key_is_needed(auth):
    held(auth, "adm")
    require_on_project(auth)
    body = login(auth).json()
    assert body["mfa_enrolment_required"] is True
    key = SoftAuthenticator()
    assert register(auth, {"X-Auth-Token": body["token"]}, key).status_code == 201
    assert login(auth).status_code == 401
    r, _ = key_login(auth, key)
    assert r.status_code == 201 and "mfa_enrolment_required" not in r.json()


def test_remove_a_key(auth):
    key = SoftAuthenticator()
    h = headers(auth)
    cid = register(auth, h, key).json()["id"]
    h = {"X-Auth-Token": key_login(auth, key)[0].json()["token"]}
    assert auth.client.delete(f"/auth/mfa/webauthn/credentials/{cid}", headers=h).status_code == 204
    assert auth.client.get("/auth/mfa/webauthn/credentials", headers=h).json()["items"] == []
    assert login(auth).status_code == 201   # no factor left
    assert auth.client.delete(f"/auth/mfa/webauthn/credentials/{cid}", headers=h).status_code == 404


def test_the_last_key_stays_where_mfa_is_required(auth):
    held(auth, "adm")
    key = SoftAuthenticator()
    cid = register(auth, headers(auth), key).json()["id"]
    require_on_project(auth)
    h = {"X-Auth-Token": key_login(auth, key)[0].json()["token"]}
    r = auth.client.delete(f"/auth/mfa/webauthn/credentials/{cid}", headers=h)
    assert r.status_code == 409


def test_totp_can_go_when_a_key_stays_where_mfa_is_required(auth):
    held(auth, "adm")
    codes = enable(auth)
    key = SoftAuthenticator()
    h = {"X-Auth-Token": login(auth, totp=codes[0]).json()["token"]}
    register(auth, h, key)
    require_on_project(auth)
    assert auth.client.post("/auth/mfa/totp/disable", json={"code": codes[1]}, headers=h).status_code == 204


def test_another_user_cannot_remove_my_key(auth):
    cid = register(auth, headers(auth), SoftAuthenticator()).json()["id"]
    assert auth.client.delete(f"/auth/mfa/webauthn/credentials/{cid}", headers=headers(auth, "u2")).status_code == 404


def test_an_admin_reset_removes_the_keys(auth):
    register(auth, headers(auth), SoftAuthenticator())
    assert auth.client.delete("/users/u1/mfa", headers=held(auth, "adm")).status_code == 204
    assert login(auth).status_code == 201
