"""Dashboard sign-in with security keys and with mfa_required: methods in the 401, the enrolment session, begin/finish."""
import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def dash(monkeypatch):
    monkeypatch.setenv("AUTH_SECRET_KEY", "test-secret")
    return importlib.import_module("services.dashboard.app.main")


class FakeAuth:
    """auth-api behind the dashboard's http client: one answer per path."""

    def __init__(self, answers):
        self.answers, self.sent = answers, []

    async def post(self, url, json=None, headers=None, **kw):
        self.sent.append((url, json))
        status, body, resp_headers = next(v for k, v in self.answers.items() if url.endswith(k))

        class Resp:
            status_code = status
            headers = resp_headers

            def json(inner):
                return body

        return Resp()


SESSION = {"token": "tok", "user": {"id": "u1", "username": "u1", "role": "member"}, "project": {"id": "p1", "name": "p"}}


def test_mfa_required_lists_the_methods(dash, monkeypatch):
    monkeypatch.setattr(dash, "_http_client", FakeAuth({
        "/auth/tokens": (401, {"detail": "mfa_required"}, {"X-Cloudx-MFA-Methods": "totp,webauthn"})}))
    r = TestClient(dash.app).post("/api/auth/session/login", json={"username": "u1", "password": "pw"})
    assert r.status_code == 401
    assert r.json() == {"detail": "mfa_required", "methods": ["totp", "webauthn"]}


def test_an_enrolment_login_opens_a_session_that_says_so(dash, monkeypatch):
    monkeypatch.setattr(dash, "_http_client", FakeAuth({
        "/auth/tokens": (201, {**SESSION, "mfa_enrolment_required": True, "expires_in": 900}, {})}))
    c = TestClient(dash.app)
    r = c.post("/api/auth/session/login", json={"username": "u1", "password": "pw"})
    assert r.status_code == 200 and r.json()["mfa_enrolment_required"] is True
    assert c.get("/api/auth/session/me").json()["mfa_enrolment"] is True


def test_a_normal_session_is_not_an_enrolment(dash, monkeypatch):
    monkeypatch.setattr(dash, "_http_client", FakeAuth({"/auth/tokens": (201, SESSION, {})}))
    c = TestClient(dash.app)
    assert "mfa_enrolment_required" not in c.post("/api/auth/session/login", json={"username": "u1", "password": "pw"}).json()
    assert c.get("/api/auth/session/me").json()["mfa_enrolment"] is False


def test_webauthn_begin_forwards_the_password_and_opens_no_session(dash, monkeypatch):
    auth = FakeAuth({"/auth/tokens/webauthn/begin": (200, {"challenge_id": "c1", "options": {"challenge": "x"}}, {})})
    monkeypatch.setattr(dash, "_http_client", auth)
    r = TestClient(dash.app).post("/api/auth/session/webauthn/begin", json={"username": "u1", "password": "pw", "project": "p1"})
    assert r.status_code == 200 and r.json()["challenge_id"] == "c1"
    assert auth.sent[0][1] == {"username": "u1", "password": "pw", "project": "p1"}
    assert "set-cookie" not in r.headers


def test_webauthn_finish_opens_the_session(dash, monkeypatch):
    auth = FakeAuth({"/auth/tokens/webauthn/finish": (201, SESSION, {})})
    monkeypatch.setattr(dash, "_http_client", auth)
    c = TestClient(dash.app)
    r = c.post("/api/auth/session/webauthn/finish", json={"challenge_id": "c1", "credential": {"id": "k"}})
    assert r.status_code == 200, r.text
    assert auth.sent[0][1] == {"challenge_id": "c1", "credential": {"id": "k"}}
    assert "set-cookie" in r.headers
    assert c.get("/api/auth/session/me").json()["username"] == "u1"


def test_webauthn_finish_refused_opens_nothing(dash, monkeypatch):
    monkeypatch.setattr(dash, "_http_client", FakeAuth({"/auth/tokens/webauthn/finish": (400, {"detail": "security key refused: x"}, {})}))
    r = TestClient(dash.app).post("/api/auth/session/webauthn/finish", json={"challenge_id": "c1", "credential": {}})
    assert r.status_code == 400 and "set-cookie" not in r.headers
