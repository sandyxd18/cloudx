"""Dashboard SSO: the start route sends the browser to the provider with a state cookie, the callback checks it,
hands the code to auth-api and opens the session; every failure lands on /login with a message."""
import importlib
import urllib.parse

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def dash(monkeypatch):
    monkeypatch.setenv("AUTH_SECRET_KEY", "test-secret")
    monkeypatch.delenv("DASHBOARD_PUBLIC_URL", raising=False)
    return importlib.import_module("services.dashboard.app.main")


class FakeAuth:
    def __init__(self, answers):
        self.answers, self.sent = answers, []

    async def post(self, url, json=None, **kw):
        self.sent.append((url, json))
        status, body = next(v for k, v in self.answers.items() if url.endswith(k))

        class Resp:
            status_code = status
            headers = {}

            def json(inner):
                return body

        return Resp()


SESSION = {"token": "tok", "user": {"id": "u1", "username": "alice", "role": "member"}, "project": {"id": "p1", "name": "p"}}
CALLBACK = "http://testserver/api/auth/session/sso/callback"
ACS = "http://testserver/api/auth/session/sso/saml/acs"


def client(dash):
    return TestClient(dash.app, follow_redirects=False)


def test_start_redirects_to_the_provider_and_sets_the_state_cookie(dash, monkeypatch):
    auth = FakeAuth({"/auth/sso/kc/authorize": (200, {"authorization_url": "https://idp/auth?state=s1", "state": "s1"})})
    monkeypatch.setattr(dash, "_http_client", auth)
    r = client(dash).get("/api/auth/session/sso/kc/start?project=demo")
    assert r.status_code == 302 and r.headers["location"] == "https://idp/auth?state=s1"
    assert auth.sent[0][1] == {"redirect_uri": CALLBACK, "acs_url": ACS, "project": "demo"}
    cookie = r.headers["set-cookie"]
    assert "cloudx_sso_state=s1" in cookie and "HttpOnly" in cookie and "samesite=lax" in cookie.lower()


def test_the_public_url_setting_wins_over_the_request(dash, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PUBLIC_URL", "https://cloud.example/")
    auth = FakeAuth({"/auth/sso/kc/authorize": (200, {"authorization_url": "https://idp/a", "state": "s1"})})
    monkeypatch.setattr(dash, "_http_client", auth)
    client(dash).get("/api/auth/session/sso/kc/start")
    assert auth.sent[0][1] == {"redirect_uri": "https://cloud.example/api/auth/session/sso/callback",
                               "acs_url": "https://cloud.example/api/auth/session/sso/saml/acs"}


def test_start_failure_goes_back_to_login_with_the_reason(dash, monkeypatch):
    monkeypatch.setattr(dash, "_http_client", FakeAuth({"/authorize": (404, {"detail": "identity provider not found"})}))
    r = client(dash).get("/api/auth/session/sso/nope/start")
    assert r.status_code == 302
    assert urllib.parse.unquote_plus(r.headers["location"]) == "/login?sso_error=identity provider not found"


def test_callback_opens_the_session(dash, monkeypatch):
    auth = FakeAuth({"/auth/sso/callback": (201, SESSION)})
    monkeypatch.setattr(dash, "_http_client", auth)
    c = client(dash)
    c.cookies.set("cloudx_sso_state", "s1")
    r = c.get("/api/auth/session/sso/callback?code=c1&state=s1")
    assert r.status_code == 302 and r.headers["location"] == "/"
    assert auth.sent[0][1] == {"state": "s1", "code": "c1", "redirect_uri": CALLBACK}
    assert "cloudx_session" in r.headers.get("set-cookie", "") or any("session" in h for h in r.headers.get_list("set-cookie"))
    assert c.get("/api/auth/session/me").json()["username"] == "alice"


def test_callback_without_the_matching_cookie_is_refused(dash, monkeypatch):
    auth = FakeAuth({"/auth/sso/callback": (201, SESSION)})
    monkeypatch.setattr(dash, "_http_client", auth)
    c = client(dash)
    c.cookies.set("cloudx_sso_state", "other")
    r = c.get("/api/auth/session/sso/callback?code=c1&state=s1")
    assert r.status_code == 302 and r.headers["location"].startswith("/login?sso_error=")
    assert auth.sent == []   # the code is never spent


def test_provider_error_and_auth_refusal_go_back_to_login(dash, monkeypatch):
    monkeypatch.setattr(dash, "_http_client", FakeAuth({"/auth/sso/callback": (403, {"detail": "no project mapping"})}))
    c = client(dash)
    r = c.get("/api/auth/session/sso/callback?error=access_denied&error_description=User+said+no&state=s1")
    assert "User said no" in urllib.parse.unquote_plus(r.headers["location"])
    c.cookies.set("cloudx_sso_state", "s1")
    r = c.get("/api/auth/session/sso/callback?code=c1&state=s1")
    assert urllib.parse.unquote_plus(r.headers["location"]) == "/login?sso_error=no project mapping"


# ── SAML: the provider POSTs its answer here (cross-site, so no cookie); auth-api checks it, the callback finishes ──

def test_saml_acs_hands_the_answer_to_auth_and_goes_to_the_callback(dash, monkeypatch):
    auth = FakeAuth({"/auth/sso/saml/acs": (200, {"state": "s1", "code": "one-time"})})
    monkeypatch.setattr(dash, "_http_client", auth)
    r = client(dash).post("/api/auth/session/sso/saml/acs", data={"SAMLResponse": "PHNhbWw+", "RelayState": "s1"})
    assert r.status_code == 303
    assert r.headers["location"] == "/api/auth/session/sso/callback?state=s1&code=one-time"
    assert len(auth.sent) == 1 and auth.sent[0][0].endswith("/auth/sso/saml/acs")
    assert auth.sent[0][1] == {"saml_response": "PHNhbWw+", "relay_state": "s1", "acs_url": ACS}
    assert "cloudx_session" not in r.headers.get("set-cookie", "")


def test_saml_acs_refusal_or_missing_fields_go_back_to_login(dash, monkeypatch):
    auth = FakeAuth({"/auth/sso/saml/acs": (401, {"detail": "the identity provider's answer was refused (SignatureError)"})})
    monkeypatch.setattr(dash, "_http_client", auth)
    r = client(dash).post("/api/auth/session/sso/saml/acs", data={"SAMLResponse": "x", "RelayState": "s1"})
    assert r.status_code in (302, 303) and "sso_error=the+identity+provider" in r.headers["location"]
    r = client(dash).post("/api/auth/session/sso/saml/acs", data={"RelayState": "s1"})
    assert r.status_code in (302, 303) and r.headers["location"].startswith("/login?sso_error=")
    assert len(auth.sent) == 1
