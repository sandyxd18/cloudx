"""The live feed (/ws/events) carries what happens in every project, so it asks who is watching, sends only what they may see,
and stops when their login does. A page of another site cannot open it, or a cloud shell, with the cookie of a user."""
import importlib
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

MEMBER = {"sub": "u1", "role": "member", "project_id": "p1"}


class Auth:
    """auth-api: the claims of each token it knows."""

    def __init__(self):
        self.tokens, self.down = {}, False

    async def get(self, url, headers=None, **kw):
        if self.down:
            raise OSError("connection refused")
        claims = self.tokens.get(headers["authorization"].removeprefix("Bearer "))

        class Resp:
            status_code = 200 if claims else 401

            def json(self):
                return claims
        return Resp()


@pytest.fixture
def feed(monkeypatch):
    monkeypatch.setenv("AUTH_SECRET_KEY", "test-secret")
    dash = importlib.import_module("services.dashboard.app.main")
    dash_auth, sessions = Auth(), {}

    class Feed:
        auth, main = dash_auth, dash

        def login(self, claims, sid="s1"):
            self.auth.tokens[f"token-{sid}"] = claims
            sessions[f"session:{sid}"] = json.dumps({"token": f"token-{sid}", "user": {}, "project": {}}).encode()

        def logout(self, sid="s1"):
            sessions.pop(f"session:{sid}")

        def open(self, path="/ws/events", sid="s1", **headers):
            client = TestClient(dash.app, cookies={"cloudx_session": sid} if sid else {})
            return client.websocket_connect(path, headers=headers)

        def closed_with(self, **kw):
            with self.open(**kw) as ws:
                with pytest.raises(WebSocketDisconnect) as gone:
                    ws.receive_text()
            return gone.value.code

    class Memcached:
        def get(self, key):
            return sessions.get(key)

    monkeypatch.setattr(dash, "_http_client", dash_auth)
    monkeypatch.setattr(dash, "_memcached", Memcached())
    monkeypatch.setattr(dash, "_ws_clients", {})
    monkeypatch.setattr(dash, "_local_sessions", {})
    return Feed()


def until(true):
    end = time.time() + 5
    while not true():
        assert time.time() < end, "waited 5 seconds"
        time.sleep(0.005)


def publish(feed, ws, *projects):
    """One event for each project (None: an event without one), then what the browser got of them."""
    until(lambda: feed.main._ws_clients)   # the login was checked
    for p in projects:
        ws.portal.call(feed.main._broadcast, {"type": "server.update", "payload": {"project_id": p} if p else {}})
    ws.portal.call(feed.main._broadcast, {"type": "end", "payload": {"project_id": "p1"}})
    got = []
    while (msg := json.loads(ws.receive_text()))["type"] != "end":
        got.append(msg["payload"].get("project_id"))
    return got


def test_without_a_login_there_is_no_feed(feed):
    assert feed.closed_with(sid=None) == 4401
    assert feed.closed_with(sid="made-up") == 4401
    assert not feed.main._ws_clients


def test_a_session_whose_token_was_revoked_gets_no_feed(feed):
    feed.login(MEMBER)
    feed.auth.tokens.clear()

    assert feed.closed_with() == 4401


def test_a_login_that_still_has_to_set_up_a_second_factor_gets_no_feed(feed):
    feed.login({**MEMBER, "mfa_enrolment": True})

    assert feed.closed_with() == 4401


def test_a_member_gets_the_events_of_the_own_project_only(feed):
    feed.login(MEMBER)

    with feed.open() as ws:
        assert publish(feed, ws, "p1", "p2", None) == ["p1"]


def test_an_admin_gets_every_event(feed):
    feed.login({"sub": "a", "role": "admin", "project_id": "p1"})

    with feed.open() as ws:
        assert publish(feed, ws, "p1", "p2", None) == ["p1", "p2", None]


def test_a_domain_admin_gets_the_events_of_the_domain(feed, monkeypatch):
    from shared import domain
    monkeypatch.setattr(domain, "domain_projects", lambda d: {"d1": ["p1", "p2"]}[d])
    feed.login({"sub": "d", "role": "member", "project_id": "p1", "domain_admin": True, "domain_id": "d1"})

    with feed.open() as ws:
        assert publish(feed, ws, "p1", "p2", "p3", None) == ["p1", "p2"]


def test_a_domain_token_gets_no_feed_even_from_an_admin(feed):
    feed.login({"sub": "a", "role": "admin", "project_id": "", "scope_type": "domain", "domain_admin": True, "domain_id": "d1"})

    assert feed.closed_with() == 4401


def test_a_token_without_a_project_gets_nothing(feed):
    feed.login({"sub": "u1", "role": "member", "project_id": ""})

    with feed.open() as ws:
        until(lambda: feed.main._ws_clients)
        ws.portal.call(feed.main._broadcast, {"type": "x", "payload": {"project_id": ""}})
        ws.portal.call(feed.main._broadcast, {"type": "x", "payload": {}})
        feed.main._ws_clients = dict.fromkeys(feed.main._ws_clients)   # sees all from here on
        ws.portal.call(feed.main._broadcast, {"type": "last", "payload": {}})
        assert json.loads(ws.receive_text())["type"] == "last"


def test_the_feed_ends_soon_after_the_logout(feed, monkeypatch):
    monkeypatch.setattr(feed.main, "FEED_RECHECK", 0.05)
    feed.login(MEMBER)

    with feed.open() as ws:
        until(lambda: feed.main._ws_clients)
        feed.logout()
        with pytest.raises(WebSocketDisconnect) as gone:
            ws.receive_text()

    assert gone.value.code == 4401


def test_messages_of_the_browser_do_not_put_the_next_check_off(feed, monkeypatch):
    monkeypatch.setattr(feed.main, "FEED_RECHECK", 0.3)
    feed.login(MEMBER)

    with feed.open() as ws:
        until(lambda: feed.main._ws_clients)
        feed.logout()
        stop = threading.Event()

        def chatter():
            while not stop.wait(0.05):
                ws.send_text("ping")
        t = threading.Thread(target=chatter, daemon=True)
        t.start()
        try:
            with pytest.raises(WebSocketDisconnect) as gone:
                ws.receive_text()
        finally:
            stop.set()
            t.join()

    assert gone.value.code == 4401


def test_another_project_is_followed_after_the_user_switched_to_it(feed, monkeypatch):
    monkeypatch.setattr(feed.main, "FEED_RECHECK", 0.05)
    feed.login(MEMBER)

    with feed.open() as ws:
        feed.login({**MEMBER, "project_id": "p2"})
        until(lambda: list(feed.main._ws_clients.values()) == [["p2"]])
        ws.portal.call(feed.main._broadcast, {"type": "x", "payload": {"project_id": "p1"}})
        ws.portal.call(feed.main._broadcast, {"type": "x", "payload": {"project_id": "p2"}})
        assert json.loads(ws.receive_text())["payload"]["project_id"] == "p2"


def test_the_browser_may_try_again_later_when_auth_does_not_answer(feed):
    feed.login(MEMBER)
    feed.auth.down = True

    assert feed.closed_with() == 1013


def test_one_browser_that_is_gone_does_not_keep_the_event_from_the_others(feed):
    class Gone:
        async def send_text(self, text):
            raise RuntimeError("closed")
    feed.login(MEMBER)

    with feed.open() as ws:
        until(lambda: feed.main._ws_clients)
        gone = Gone()
        feed.main._ws_clients = {gone: None, **feed.main._ws_clients}
        assert publish(feed, ws, "p1") == ["p1"]
        assert gone not in feed.main._ws_clients


@pytest.mark.parametrize("path", ["/ws/events", "/ws/xshell", "/xide-proxy/socket"])
def test_a_page_of_another_site_cannot_use_the_cookie(feed, monkeypatch, path):
    def started(*a, **kw):
        raise AssertionError("something was started")
    monkeypatch.setattr(feed.main.asyncio, "create_subprocess_exec", started)
    monkeypatch.setattr(feed.main.websockets, "connect", started)
    feed.login(MEMBER)

    assert feed.closed_with(path=path, origin="https://evil.example") == 4403


@pytest.mark.parametrize("origin, host", [
    ("http://testserver", "testserver"),
    ("https://cloud.example:8443", "cloud.example"),        # a proxy that passes the name without the port
    ("http://[2001:db8::1]:8080", "[2001:db8::1]:8080"),
    ("https://console.example", "10.0.0.5:8080"),           # a proxy that changes the name: listed in CORS_ORIGINS
])
def test_the_dashboards_own_pages_may_open_the_feed(feed, monkeypatch, origin, host):
    monkeypatch.setenv("CORS_ORIGINS", "https://console.example")
    feed.login(MEMBER)

    with feed.open(origin=origin, host=host) as ws:
        assert publish(feed, ws, "p1") == ["p1"]
