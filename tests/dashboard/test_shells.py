"""XShell is a shell on the controller and XIDE an editor with one: both are off unless the operator turns them on, both are for
system admins only, neither hands out the keys of the cloud, and a workspace cannot be a directory outside the workspaces."""
import importlib
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

ADMIN = {"sub": "a1", "username": "root-admin", "role": "admin", "project_id": "p1"}
MEMBER = {"sub": "u1", "username": "alice", "role": "member", "project_id": "p1"}
DOMAIN_ADMIN = {**MEMBER, "domain_admin": True, "domain_id": "d1"}


@pytest.fixture
def dash(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTH_SECRET_KEY", "the-signing-key")
    monkeypatch.setenv("KEY_MANAGER_MASTER_KEY", "the-master-key")
    monkeypatch.setenv("DATABASE_URL", "postgresql://cloudx:pw@db/cloudx")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SSL_CERT_FILE", "/etc/cloudx/tls/ca-bundle.pem")
    monkeypatch.setenv("XSHELL_ENABLED", "true")
    monkeypatch.setenv("XIDE_ENABLED", "true")
    main = importlib.import_module("services.dashboard.app.main")
    main.tokens, main.sessions, main.proxied = {}, {}, []

    class Http:
        async def get(self, url, headers=None, **kw):
            claims = main.tokens.get(headers["authorization"].removeprefix("Bearer "))

            class Resp:
                status_code = 200 if claims else 401

                def json(self):
                    return claims
            return Resp()

        async def request(self, method, url, **kw):
            main.proxied.append(url)

            class Resp:
                status_code, content, headers = 200, b"editor", {"content-type": "text/plain"}
            return Resp()

    class Memcached:
        def get(self, key):
            return main.sessions.get(key)

    monkeypatch.setattr(main, "_http_client", Http())
    monkeypatch.setattr(main, "_memcached", Memcached())
    monkeypatch.setattr(main, "_local_sessions", {})
    root = tmp_path / "workspaces"
    monkeypatch.setattr(main, "XIDE_ROOT", root)
    monkeypatch.setattr(main, "XIDE_META_FILE", root / ".cloudx-xide-workspaces.json")
    return main


def browser(dash, claims):
    if claims is None:
        return TestClient(dash.app)
    dash.tokens["t"] = claims
    dash.sessions["session:s"] = json.dumps({"token": "t", "user": {"username": claims["username"], "role": claims["role"]}, "project": {"id": "p1"}}).encode()
    return TestClient(dash.app, cookies={"cloudx_session": "s"})


def closed(ws):
    while True:
        message = ws.receive()
        if message["type"] == "websocket.close":
            return message["code"]


@pytest.fixture
def nothing_starts(dash, monkeypatch):
    def started(*a, **kw):
        raise AssertionError("something was started")
    monkeypatch.setattr(dash.asyncio, "create_subprocess_exec", started)
    monkeypatch.setattr(dash.websockets, "connect", started)


# ── who may ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/ws/xshell", "/xide-proxy/socket"])
@pytest.mark.parametrize("who", [None, MEMBER, DOMAIN_ADMIN, {**ADMIN, "mfa_enrolment": True},
                                 {**ADMIN, "scope_type": "domain", "domain_admin": True, "domain_id": "d1"}])
def test_only_a_system_admin_gets_a_shell_or_an_editor(dash, nothing_starts, path, who):
    with browser(dash, who).websocket_connect(path) as ws:
        assert closed(ws) in (4401, 4403)


@pytest.mark.parametrize("path, setting", [("/ws/xshell", "XSHELL_ENABLED"), ("/xide-proxy/socket", "XIDE_ENABLED")])
@pytest.mark.parametrize("value", [None, "", "false"])
def test_both_are_off_unless_the_operator_turns_them_on(dash, nothing_starts, monkeypatch, path, setting, value):
    monkeypatch.delenv(setting) if value is None else monkeypatch.setenv(setting, value)

    with browser(dash, ADMIN).websocket_connect(path) as ws:
        assert closed(ws) == 4403


@pytest.mark.parametrize("who, on, status", [(None, "true", 401), (MEMBER, "true", 403), (DOMAIN_ADMIN, "true", 403), (ADMIN, "false", 404)])
def test_the_workspaces_and_the_editor_follow_the_same_rule(dash, monkeypatch, who, on, status):
    monkeypatch.setenv("XIDE_ENABLED", on)
    c = browser(dash, who)

    answers = [c.get("/api/xide/workspaces"), c.post("/api/xide/workspaces", json={"name": "w"}), c.delete("/api/xide/workspaces/x"),
               c.get("/xide-proxy/"), c.get("/xide-proxy/static/x.js"), c.post("/xide-proxy/x")]

    assert [r.status_code for r in answers] == [status] * 6
    assert dash.proxied == [] and not dash.XIDE_ROOT.exists()


def test_a_revoked_token_is_refused_although_the_session_is_still_there(dash):
    c = browser(dash, ADMIN)
    dash.tokens.clear()

    assert c.get("/api/xide/workspaces").status_code == 401


# ── what a shell gets ─────────────────────────────────────────────────────────

def test_the_shell_does_not_get_the_keys_of_the_cloud(dash):
    with browser(dash, ADMIN).websocket_connect("/ws/xshell") as ws:
        ws.send_text("env; echo the-$((40+2))-end\n")
        text = ""
        while "the-42-end" not in text:
            message = ws.receive()
            assert message["type"] == "websocket.send", message
            text += message.get("text") or (message.get("bytes") or b"").decode()

    assert "the-signing-key" not in text and "the-master-key" not in text and "postgresql://" not in text
    assert f"CLOUDX_AUTH_URL={dash.AUTH_API_URL}" in text and "127.0.0.1:8003" not in text   # the catalog has the other addresses
    assert "CLOUDX_TOKEN=t" in text and "SSL_CERT_FILE=/etc/cloudx/tls/ca-bundle.pem" in text   # what the CLI needs


@pytest.mark.parametrize("change", ["logout", "no longer admin"])
def test_the_shell_ends_soon_after_the_login_does(dash, monkeypatch, change):
    monkeypatch.setattr(dash, "FEED_RECHECK", 0.1)
    procs, spawn = [], dash.asyncio.create_subprocess_exec

    async def spy(*a, **kw):
        procs.append(await spawn(*a, **kw))
        return procs[-1]
    monkeypatch.setattr(dash.asyncio, "create_subprocess_exec", spy)

    with browser(dash, ADMIN).websocket_connect("/ws/xshell") as ws:
        ws.receive_text()   # the welcome
        if change == "logout":
            dash.sessions.clear()
        else:
            dash.tokens["t"] = MEMBER
        assert closed(ws) in (4401, 4403)
        end = time.time() + 5
        while procs[0].returncode is None and time.time() < end:
            time.sleep(0.02)

    assert procs[0].returncode is not None


def test_a_short_outage_of_auth_does_not_end_the_shell(dash, monkeypatch):
    monkeypatch.setattr(dash, "FEED_RECHECK", 0.05)
    with browser(dash, ADMIN).websocket_connect("/ws/xshell") as ws:
        ws.receive_text()
        asked = threading.Event()

        class Down:
            async def get(self, *a, **kw):
                asked.set()
                raise OSError("connection refused")
        monkeypatch.setattr(dash, "_http_client", Down())
        assert asked.wait(5)
        ws.send_text("echo still-$((1+1))\n")
        text = ""
        while "still-2" not in text:
            message = ws.receive()
            assert message["type"] == "websocket.send", message
            text += message.get("text") or (message.get("bytes") or b"").decode()


def test_the_editor_gets_the_query_but_not_the_session_of_the_user(dash, monkeypatch):
    from websockets.sync.server import serve
    asked = []

    def code_server(conn):
        asked.append((conn.request.path, conn.request.headers.get("Cookie")))
        for message in conn:
            conn.send(message)
    server = serve(code_server, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(dash, "XIDE_WS_BACKEND", f"ws://127.0.0.1:{server.socket.getsockname()[1]}")
    try:
        with browser(dash, ADMIN).websocket_connect("/xide-proxy/stable?reconnectionToken=x") as ws:
            ws.send_bytes(b"one")
            ws.send_text("two")
            assert (ws.receive_bytes(), ws.receive_text()) == (b"one", "two")
    finally:
        server.shutdown()

    assert asked == [("/stable?reconnectionToken=x", None)]


# ── workspaces ────────────────────────────────────────────────────────────────

def test_a_workspace_is_made_listed_and_deleted(dash):
    c = browser(dash, ADMIN)

    made = c.post("/api/xide/workspaces", json={"name": "my work.1"})
    listed = c.get("/api/xide/workspaces").json()["items"]
    there = (dash.XIDE_ROOT / "root-admin" / "my work.1").is_dir()
    gone = c.delete(f"/api/xide/workspaces/{made.json()['workspace']['id']}")

    assert made.status_code == 200 and [w["name"] for w in listed] == ["my work.1"] and there
    assert gone.status_code == 200 and not (dash.XIDE_ROOT / "root-admin" / "my work.1").exists()


@pytest.mark.parametrize("name", ["{outside}", "../../outside", "..", ".", "a/b", "a\0b", "x" * 65, "-rf"])
def test_a_workspace_cannot_be_a_directory_outside_the_workspaces(dash, tmp_path, name):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_text("keep")
    c = browser(dash, ADMIN)

    r = c.post("/api/xide/workspaces", json={"name": name.format(outside=outside)})
    if r.status_code == 200:
        c.delete(f"/api/xide/workspaces/{r.json()['workspace']['id']}")

    assert r.status_code == 400 and (outside / "file").read_text() == "keep"


@pytest.mark.parametrize("trick", ["an old entry with such a path", "a link in place of the owner's directory"])
def test_deleting_a_workspace_never_leaves_the_workspaces(dash, tmp_path, trick):
    outside = tmp_path / "outside"
    (outside / "w").mkdir(parents=True)
    (outside / "w" / "file").write_text("keep")
    dash.XIDE_ROOT.mkdir()
    entry = {"id": "x", "name": "w", "owner": "root-admin", "path": str(dash.XIDE_ROOT / "root-admin" / "w")}
    if trick.startswith("an old"):
        entry |= {"name": str(outside / "w"), "path": str(outside / "w")}
    else:
        (dash.XIDE_ROOT / "root-admin").symlink_to(outside)
    dash.XIDE_META_FILE.write_text(json.dumps([entry]))
    c = browser(dash, ADMIN)

    assert c.delete("/api/xide/workspaces/x").status_code == 200
    assert (outside / "w" / "file").read_text() == "keep"
    assert c.get("/api/xide/workspaces").json()["items"] == []


# ── what the pages show ───────────────────────────────────────────────────────

@pytest.mark.parametrize("who, xshell, xide, shown", [(ADMIN, "true", "true", (True, True)), (ADMIN, "true", "false", (True, False)),
                                                      (ADMIN, "false", "false", (False, False)), (MEMBER, "true", "true", (False, False))])
@pytest.mark.parametrize("cookie", [True, False])
def test_the_pages_learn_what_to_show(dash, monkeypatch, who, xshell, xide, shown, cookie):
    monkeypatch.setenv("XSHELL_ENABLED", xshell)
    monkeypatch.setenv("XIDE_ENABLED", xide)
    c = browser(dash, who)
    me = (c if cookie else TestClient(dash.app, headers={"authorization": "Bearer t"})).get("/api/auth/session/me").json()

    assert (me["xshell"], me["xide"]) == shown
