"""A command in a container: the link that works once, and the session on the node."""
import http.server
import json
import socketserver
import struct
import threading
import time
from datetime import timedelta

import pytest
from shared import console_token
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from services.container_worker.app import execs
from tests.container.test_container_api import ct  # noqa: F401
from tests.container.test_lifecycle import away, m, mk

NODE = "http://comp01:6081"


@pytest.fixture
def web(ct, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AUTH_SECRET_KEY", "test-secret")
    monkeypatch.delenv("CONSOLE_BASE_URL", raising=False)
    ct.events = []
    monkeypatch.setattr(m(), "publish_event", lambda t, p: ct.events.append((t, p)))
    ct.get("/internal/ct-agent/node1", params={"exec_url": NODE})
    ct.cid = mk(ct).json()["id"]
    ct.post("/internal/ct-agent/node1/report", json={"containers": {ct.cid: {"state": "running"}}})
    return ct


def ask(c, **body):
    return c.post(f"/containers/{c.cid}/exec", json=body)


def redeem(c, token, host="node1"):
    return c.post(f"/internal/ct-agent/{host}/exec", json={"token": token})


def test_a_link_works_once_and_only_on_its_node(web):
    got = ask(web, command=["ls", "-l"], tty=False).json()
    assert got["url"] == f"ws://comp01:6081/exec/{got['token']}" and got["expires_in"] == 60
    assert console_token.decode(got["token"], console_token.EXEC_TYPE)["px"] == NODE
    assert redeem(web, got["token"], "node2").status_code == 403
    assert redeem(web, got["token"]).json() == {"container_id": web.cid, "command": ["ls", "-l"], "tty": False}
    assert redeem(web, got["token"]).status_code == 403
    kind, event = web.events[-1]
    assert kind == "container.exec" and event["container_id"] == web.cid and "ls" not in json.dumps(event)


def test_the_link_leads_through_the_dashboard_when_there_is_one_address(web, monkeypatch):
    monkeypatch.setenv("CONSOLE_BASE_URL", "https://cloud.example.com/")
    got = ask(web).json()
    assert got["url"] == f"wss://cloud.example.com/container-exec/{got['token']}"


def test_other_tokens_and_old_ones_open_nothing(web, monkeypatch):
    server = console_token.issue_token("srv1", "node1", 5901, domain="d", proxy=NODE)
    assert redeem(web, server).status_code == 403 and redeem(web, "x").status_code == 403
    token = ask(web).json()["token"]
    with pytest.raises(ValueError):
        console_token.decode(token)   # and it opens no console of a server
    real = m().now
    monkeypatch.setattr(m(), "now", lambda: real() + timedelta(seconds=61))
    assert redeem(web, token).status_code == 403


def test_when_there_is_nothing_to_run_in(web):
    for bad in ({"command": []}, {"command": [""]}, {"command": ["a\0"]}, {"command": ["a"] * 65}, {"user": "root"}):
        assert ask(web, **bad).status_code == 422, bad
    token = ask(web).json()["token"]
    web.post(f"/containers/{web.cid}/stop")
    assert ask(web).status_code == 409
    web.post("/internal/ct-agent/node1/report", json={"containers": {web.cid: {"state": "running"}}})
    away(seconds=31)
    assert ask(web).status_code == 503
    web.get("/internal/ct-agent/node1")   # a worker that has no port for it
    assert ask(web).status_code == 503
    web.delete(f"/containers/{web.cid}")
    assert redeem(web, token).status_code == 409
    web.who.update(project_id="p2")
    assert ask(web).status_code == 404


# --- on the node, with a Docker that knows only exec ---

class FakeDocker(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def answer(self, code, body=None):
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.answer(200, {"Running": self.server.running, "ExitCode": None if self.server.running else 7, "Pid": 4242})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        self.server.asked.append((self.path, body))
        if self.path.endswith("/start"):
            self.send_response(101)
            self.end_headers()
            self.wfile.flush()
            self.server.running = True
            self.server.talk(self.rfile, self.wfile)
            self.close_connection = True
        elif "/resize" in self.path:
            self.answer(200)
        elif "ct-gone" in self.path:
            self.answer(404, {"message": "No such container: ct-gone"})
        else:
            self.answer(201, {"Id": "e" * 64})


class Unix(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def get_request(self):
        return self.socket.accept()[0], ("docker", 0)


@pytest.fixture
def docker(monkeypatch, tmp_path):
    server = Unix(str(tmp_path / "d.sock"), FakeDocker)
    server.asked, server.running, server.killed, server.jobs = [], False, [], {}
    monkeypatch.setattr(execs, "SOCKET", str(tmp_path / "d.sock"))
    monkeypatch.setattr(execs, "_redeem", lambda token, host: server.jobs.pop(token, None))

    def kill(pid, sig):
        server.killed.append((pid, sig))
        server.running = False
    monkeypatch.setattr(execs.os, "kill", kill)
    for name in ("CONSOLE_PROXY_CERT", "CONSOLE_PROXY_KEY", "CONSOLE_PROXY_HOST"):
        monkeypatch.delenv(name, raising=False)
    threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    node = execs.start("node1", 0)
    server.url = f"ws://127.0.0.1:{node.socket.getsockname()[1]}/exec/"
    yield server
    node.shutdown()
    server.shutdown()
    server.server_close()


def part(stream, data):
    return struct.pack(">BxxxI", stream, len(data)) + data


def test_output_errors_and_the_exit_code(docker):
    def talk(r, w):
        assert r.read() == b"hello"   # until the user says that this was all
        w.write(part(1, b"out") + part(2, b"err"))
        w.flush()
        docker.running = False
    docker.talk, docker.jobs["t"] = talk, {"container_id": "c1", "command": ["cat"], "tty": False}
    with connect(docker.url + "t") as ws:
        ws.send(b"\0hel")
        ws.send("text is not for the command")
        ws.send(b"\0lo")
        ws.send(b"\0")
        assert list(ws) == [b"\1out", b"\2err", b'\3{"exit_code": 7}']
    assert docker.asked[0] == ("/containers/ct-c1/exec", {"AttachStdin": True, "AttachStdout": True, "AttachStderr": True, "Tty": False, "Cmd": ["cat"], "Env": []})
    assert docker.killed == []


def test_a_terminal_is_hung_up_when_its_user_goes(docker):
    def talk(r, w):
        w.write(r.readline().upper())
        w.flush()
        r.read()
    docker.talk, docker.jobs["t"] = talk, {"container_id": "c1", "command": ["sh"], "tty": True}
    with connect(docker.url + "t") as ws:
        ws.send(b'\4{"cols": 100, "rows": 99999}')
        ws.send(b"\0ls\n")
        assert ws.recv() == b"\1LS\n"
    for _ in range(100):
        if docker.killed and not execs._sessions:
            break
        time.sleep(0.05)
    assert docker.killed == [(4242, execs.signal.SIGHUP)] and not execs._sessions
    assert (f"/exec/{'e' * 64}/resize?h=1000&w=100", {}) in docker.asked


def test_what_does_not_start_says_why(docker):
    docker.jobs["t"] = {"container_id": "gone", "command": ["sh"], "tty": True}
    for path, why in (("t", "No such container"), ("t", "not valid any more"), ("../x", "not valid any more")):
        with connect(docker.url + path) as ws, pytest.raises(ConnectionClosed) as e:
            ws.recv()
        assert why in e.value.rcvd.reason


def test_where_the_node_is_reached(docker, monkeypatch):
    assert execs.address("comp01") == "http://comp01:6081"
    monkeypatch.setenv("CONSOLE_PROXY_HOST", "203.0.113.9")
    monkeypatch.setenv("CONSOLE_PROXY_CERT", "/c")
    assert execs.address("comp01") == "https://203.0.113.9:6081"
    assert execs.start("comp01", 0) is None   # a certificate without its key: not in the clear instead
