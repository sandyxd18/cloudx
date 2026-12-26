"""The dashboard is the one address a browser needs for a server console: it checks the console token that compute-api signed,
asks the node's own noVNC proxy (the address is in the token) for the page and the files, and pipes the WebSocket to it. The
node's proxy still checks the token itself, so the dashboard adds a route, not a way around it."""
import importlib

import pytest
from fastapi.testclient import TestClient
from shared import console_token


@pytest.fixture
def dash(monkeypatch):
    monkeypatch.setenv("AUTH_SECRET_KEY", "test-secret")
    return importlib.import_module("services.dashboard.app.main")


def token(proxy="http://comp01.test:6080", **kw):
    return console_token.issue_token("srv1", "comp01", 5901, domain="instance-1", proxy=proxy, **kw)


class FakeHttp:
    def __init__(self, status=200, body=b"<html>novnc</html>", ctype="text/html"):
        self.asked, self.status, self.body, self.ctype = [], status, body, ctype

    async def get(self, url, headers=None):
        self.asked.append(url)

        class Resp:
            status_code, content, headers = self.status, self.body, {"content-type": self.ctype}

        return Resp()


def test_the_page_and_its_files_come_from_the_nodes_proxy(dash, monkeypatch):
    http = FakeHttp()
    monkeypatch.setattr(dash, "_http_client", http)
    t = token()
    client = TestClient(dash.app)

    page = client.get(f"/console/{t}/vnc.html?autoconnect=1&path=console/{t}/websockify")
    script = client.get(f"/console/{t}/app/ui.js")

    assert page.status_code == 200 and page.text == "<html>novnc</html>" and page.headers["content-type"].startswith("text/html")
    assert script.status_code == 200
    assert http.asked == ["http://comp01.test:6080/vnc.html?autoconnect=1&path=console/" + t + "/websockify",
                          "http://comp01.test:6080/app/ui.js"]


@pytest.mark.parametrize("bad", ["garbage", "expired", "no-proxy"])
def test_a_token_that_is_forged_expired_or_has_no_proxy_is_refused_before_any_request(dash, monkeypatch, bad):
    http = FakeHttp()
    monkeypatch.setattr(dash, "_http_client", http)
    t = {"garbage": "garbage", "expired": token(ttl=-1), "no-proxy": token(proxy=None)}[bad]

    r = TestClient(dash.app).get(f"/console/{t}/vnc.html")

    assert r.status_code == 403 and http.asked == []


def test_a_login_token_is_not_a_console_token(dash, monkeypatch):
    from jose import jwt
    http = FakeHttp()
    monkeypatch.setattr(dash, "_http_client", http)
    t = jwt.encode({"typ": "login", "px": "http://comp01.test:6080", "exp": 9999999999}, "test-secret", algorithm="HS256")

    assert TestClient(dash.app).get(f"/console/{t}/vnc.html").status_code == 403 and http.asked == []


def test_the_dashboard_does_not_fetch_a_path_that_climbs_out_of_the_proxy(dash, monkeypatch):
    http = FakeHttp()
    monkeypatch.setattr(dash, "_http_client", http)
    t = token()

    r = TestClient(dash.app).get(f"/console/{t}/..%2f..%2fetc/passwd")

    assert http.asked == [] or ".." not in http.asked[0]
    assert r.status_code in (200, 400, 404)


def test_a_node_that_does_not_answer_is_a_502(dash, monkeypatch):
    class Down:
        async def get(self, url, headers=None):
            raise OSError("connection refused")

    monkeypatch.setattr(dash, "_http_client", Down())

    r = TestClient(dash.app).get(f"/console/{token()}/vnc.html")

    assert r.status_code == 502 and "connection refused" not in r.text


# ── the WebSocket ───────────────────────────────────────────────────────────────

class FakeUpstream:
    """What websockets.connect hands back: echoes what the browser sends, after one greeting from the VM."""

    def __init__(self, opened):
        self.opened, self.sent, self.queue = opened, [], [b"RFB 003.008\n"]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def send(self, data):
        self.sent.append(data)

    async def recv(self):
        import asyncio
        while not self.queue:
            await asyncio.sleep(0.01)
        return self.queue.pop(0)

    def __aiter__(self):
        return self

    async def __anext__(self):
        import asyncio
        while not self.queue:
            await asyncio.sleep(0.01)
        return self.queue.pop(0)


def test_the_websocket_is_piped_to_the_nodes_websockify_with_the_same_token(dash, monkeypatch):
    opened = []
    upstream = FakeUpstream(opened)
    monkeypatch.setattr(dash.websockets, "connect", lambda url, **kw: opened.append((url, kw)) or upstream)
    t = token(proxy="https://comp01.test:6080")
    client = TestClient(dash.app)

    with client.websocket_connect(f"/console/{t}/websockify", subprotocols=["binary"]) as ws:
        assert ws.accepted_subprotocol == "binary"
        assert ws.receive_bytes() == b"RFB 003.008\n"
        ws.send_bytes(b"RFB 003.008\n")
    url, kw = opened[0]
    assert url == f"wss://comp01.test:6080/websockify?token={t}" and kw["subprotocols"] == ["binary"]
    assert upstream.sent == [b"RFB 003.008\n"]


def test_a_bad_token_never_opens_a_connection_to_a_node(dash, monkeypatch):
    opened = []
    monkeypatch.setattr(dash.websockets, "connect", lambda url, **kw: opened.append(url))
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with TestClient(dash.app).websocket_connect("/console/garbage/websockify", subprotocols=["binary"]):
            pass

    assert opened == []


def test_the_dashboards_own_console_page_is_still_served_to_a_browser_that_reloads_it(dash):
    """/console/<server id> is a page of the dashboard (the SPA), /console/<token>/... is the proxy. Found in the browser on the lab: the
    SPA fallback refused every path under console/, so reloading the console page was a 404."""
    r = TestClient(dash.app).get("/console/fff075e3-827c-480a-915f-0f3e5a638f22?name=vm-a")

    assert r.status_code != 404 or r.text != "Not found"
    assert r.status_code in (200, 503)   # the page, or "Dashboard not built yet" where the tests have no static files


# ── a command in a container ────────────────────────────────────────────────────

def test_a_command_in_a_container_is_piped_to_its_node(dash, monkeypatch):
    opened = []
    upstream = FakeUpstream(opened)
    monkeypatch.setattr(dash.websockets, "connect", lambda url, **kw: opened.append(url) or upstream)
    t = console_token.issue_exec_token("s1", "https://comp01.test:6081", 60)

    with TestClient(dash.app).websocket_connect(f"/container-exec/{t}") as ws:
        ws.receive_bytes()
        ws.send_bytes(b"\0ls\n")
        for _ in range(100):
            if upstream.sent:
                break
            __import__("time").sleep(0.01)
    assert opened == [f"wss://comp01.test:6081/exec/{t}"] and upstream.sent == [b"\0ls\n"]


def test_a_console_token_and_an_exec_token_do_not_open_each_other(dash, monkeypatch):
    from starlette.websockets import WebSocketDisconnect
    opened = []
    monkeypatch.setattr(dash.websockets, "connect", lambda url, **kw: opened.append(url))
    execs = console_token.issue_exec_token("s1", "http://comp01.test:6081", 60)
    for path in (f"/container-exec/{token()}", f"/console/{execs}/websockify", "/container-exec/garbage"):
        with pytest.raises(WebSocketDisconnect), TestClient(dash.app).websocket_connect(path):
            pass
    assert opened == [] and TestClient(dash.app).get(f"/console/{execs}/vnc.html").status_code == 403


def test_the_browser_hears_why_the_node_ended_it(dash, monkeypatch):
    from starlette.websockets import WebSocketDisconnect

    class Refuses(FakeUpstream):
        close_code, close_reason = 1008, "this link is not valid any more"

        async def __anext__(self):
            raise StopAsyncIteration
    monkeypatch.setattr(dash.websockets, "connect", lambda url, **kw: Refuses([]))
    t = console_token.issue_exec_token("s1", "http://comp01.test:6081", 60)
    with TestClient(dash.app).websocket_connect(f"/container-exec/{t}") as ws, pytest.raises(WebSocketDisconnect) as e:
        ws.receive_bytes()
    assert (e.value.code, e.value.reason) == (1008, "this link is not valid any more")
