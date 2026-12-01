"""The dashboard's sign-in passes the second factor to auth-api and lets `mfa_required` reach the login page (which then asks for a code)."""
import importlib

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def dash(monkeypatch):
    monkeypatch.setenv("AUTH_SECRET_KEY", "test-secret")
    return importlib.import_module("services.dashboard.app.main")


class FakeAuth:
    def __init__(self, status=201, body=None):
        self.sent, self.status = [], status
        self.body = body if body is not None else {"token": "tok", "user": {"username": "u1"}, "project": {"name": "p"}}

    async def post(self, url, json=None, **kw):
        self.sent.append((url, json))

        class Resp:
            status_code = self.status

            def json(inner):
                return self.body

        return Resp()


def test_the_code_is_forwarded_to_auth_api(dash, monkeypatch):
    auth = FakeAuth()
    monkeypatch.setattr(dash, "_http_client", auth)

    r = TestClient(dash.app).post("/api/auth/session/login", json={"username": "u1", "password": "pw", "totp": "123456"})

    assert r.status_code == 200, r.text
    assert auth.sent[0][1]["totp"] == "123456"


def test_without_a_code_none_is_sent(dash, monkeypatch):
    auth = FakeAuth()
    monkeypatch.setattr(dash, "_http_client", auth)

    TestClient(dash.app).post("/api/auth/session/login", json={"username": "u1", "password": "pw"})

    assert "totp" not in auth.sent[0][1]


def test_mfa_required_reaches_the_login_page_as_a_401_with_that_detail(dash, monkeypatch):
    monkeypatch.setattr(dash, "_http_client", FakeAuth(401, {"detail": "mfa_required"}))

    r = TestClient(dash.app).post("/api/auth/session/login", json={"username": "u1", "password": "pw"})

    assert r.status_code == 401 and r.json()["detail"] == "mfa_required"
    assert "set-cookie" not in r.headers   # no session without the second factor
