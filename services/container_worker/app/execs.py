"""Commands that users run in the containers of this node, over a WebSocket on port 6081.

A session starts at container-api (POST /containers/{id}/exec), which gives a link with a token that works once. This node does
not judge the token: it hands it to container-api, which answers what to run and where. The command then runs through the Docker
API, inside the limits, the capabilities and the network of the container.

Every message is binary, and its first byte says what it is: 0 input (nothing more: the input is over), 1 output, 2 errors,
3 the end, as JSON with `exit_code`, 4 the size of the terminal, as JSON with `cols` and `rows`.
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import signal
import socket
import ssl
import struct
import threading
import time

import requests
from shared import catalog
from shared.internal import internal_headers
from websockets.exceptions import ConnectionClosed
from websockets.sync.server import ServerConnection, serve

log = logging.getLogger("container-exec")
PORT = 6081
SOCKET = os.getenv("CONTAINER_DOCKER_SOCKET", "/var/run/docker.sock")
MAX_SESSIONS = 64
STDIN, STDOUT, STDERR, END, SIZE = range(5)

_sessions: dict[str, "Session"] = {}   # id of the exec at Docker -> the session
_places = threading.Semaphore(MAX_SESSIONS)


def address(host: str) -> str:
    """Where this node is reached for a session. The same three settings as for the console of servers, port 6080."""
    scheme = "https" if os.getenv("CONSOLE_PROXY_CERT", "").strip() else "http"
    return f"{scheme}://{os.getenv('CONSOLE_PROXY_HOST', '').strip() or host}:{PORT}"


class Docker(http.client.HTTPConnection):
    def __init__(self, timeout: float | None = 20):
        super().__init__("docker", timeout=timeout)

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(SOCKET)


def docker(method: str, path: str, body: dict | None = None) -> dict:
    conn = Docker()
    try:
        conn.request(method, path, body=json.dumps(body) if body is not None else None, headers={"Content-Type": "application/json"})
        r = conn.getresponse()
        text = r.read()
        got = json.loads(text) if text.strip() else {}
        if r.status >= 400:
            raise RuntimeError(got.get("message") or f"Docker answered {r.status}")
        return got
    finally:
        conn.close()


class Session:
    """One command in one container."""

    def __init__(self, container: str, command: list[str], tty: bool):
        self.tty = tty
        self.id = docker("POST", f"/containers/{container}/exec",
                         {"AttachStdin": True, "AttachStdout": True, "AttachStderr": True, "Tty": tty, "Cmd": command, "Env": ["TERM=xterm-256color"] if tty else []})["Id"]
        self.conn = Docker()
        try:
            self.conn.request("POST", f"/exec/{self.id}/start", body=json.dumps({"Detach": False, "Tty": tty}),
                              headers={"Content-Type": "application/json", "Connection": "Upgrade", "Upgrade": "tcp"})
            r = self.conn.getresponse()
            if r.status != 101:
                raise RuntimeError(f"Docker answered {r.status}: {r.read(300).decode(errors='replace')}")
        except BaseException:
            self.conn.close()
            raise
        self.sock, self.out = self.conn.sock, r.fp
        self.sock.settimeout(None)

    def write(self, data: bytes) -> None:
        self.sock.sendall(data)

    def no_more_input(self) -> None:
        self.sock.shutdown(socket.SHUT_WR)

    def resize(self, cols: int, rows: int) -> None:
        docker("POST", f"/exec/{self.id}/resize?h={min(max(int(rows), 1), 1000)}&w={min(max(int(cols), 1), 1000)}")

    def output(self):
        """(1 or 2, bytes) as they come. Without a terminal Docker puts 8 bytes before each part: which stream, and how long."""
        while True:
            if self.tty:
                if not (data := self.out.read1(65536)):
                    return
                yield STDOUT, data
                continue
            head = self.out.read(8)
            if len(head) < 8:
                return
            which, left = head[0], struct.unpack(">I", head[4:])[0]
            while left:
                if not (data := self.out.read1(min(left, 65536))):
                    return
                left -= len(data)
                yield STDERR if which == 2 else STDOUT, data

    def exit_code(self) -> int | None:
        for _ in range(20):   # the output can be over a moment before Docker knows the code
            state = docker("GET", f"/exec/{self.id}/json")
            if not state.get("Running"):
                return state.get("ExitCode")
            time.sleep(0.1)
        return None

    def hang_up(self) -> None:
        """End what still runs, as when a terminal is closed: Docker leaves it running when nobody listens any more."""
        try:
            for sig in (signal.SIGHUP, signal.SIGKILL):
                state = docker("GET", f"/exec/{self.id}/json")
                if not state.get("Running") or not state.get("Pid"):
                    return
                os.kill(state["Pid"], sig)
                for _ in range(20):
                    if not docker("GET", f"/exec/{self.id}/json").get("Running"):
                        return
                    time.sleep(0.1)
        except (OSError, RuntimeError, ValueError, http.client.HTTPException) as exc:
            log.warning("exec %s may still run: %s", self.id[:12], exc)

    def end(self) -> None:
        """Whoever waits for output waits no more."""
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:   # it is closed already
            pass

    def close(self) -> None:
        self.end()
        self.conn.close()


def _redeem(token: str, host: str) -> dict | None:
    """What the token stands for: {"container_id", "command", "tty"}; None when container-api does not know it (any more)."""
    r = requests.post(f"{catalog.url('container').rstrip('/')}/internal/ct-agent/{host}/exec", json={"token": token}, headers=internal_headers(), timeout=10)
    if r.status_code in (403, 404, 409, 422):
        return None
    r.raise_for_status()
    return r.json()


def _input(ws: ServerConnection, s: Session) -> None:
    """From the user to the command, until one of them is gone."""
    try:
        for message in ws:
            if not isinstance(message, bytes) or not message:
                continue
            what, data = message[0], message[1:]
            if what == STDIN:
                s.write(data) if data else s.no_more_input()
            elif what == SIZE and s.tty:
                size = json.loads(data)
                s.resize(size["cols"], size["rows"])
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, http.client.HTTPException) as exc:
        log.info("exec %s: the input ended: %s", s.id[:12], exc)
    except ConnectionClosed:
        pass
    finally:
        s.hang_up()   # a command that has ended is not touched; else nobody would see what it does
        s.end()


def _handle(ws: ServerConnection, host: str) -> None:
    path = ws.request.path.partition("?")[0]
    if not path.startswith("/exec/"):
        return ws.close(1008, "not found")
    try:
        job = _redeem(path.removeprefix("/exec/"), host)
    except (requests.RequestException, catalog.CatalogError, ValueError) as exc:
        log.warning("exec refused: container-api does not answer: %s", type(exc).__name__)   # the message could hold the token
        return ws.close(1011, "container-api does not answer")
    if job is None:
        return ws.close(1008, "this link is not valid any more")
    if not _places.acquire(blocking=False):
        return ws.close(1013, "too many sessions on this node")
    try:
        _run(ws, job)
    finally:
        _places.release()


def _run(ws: ServerConnection, job: dict) -> None:
    try:
        s = Session(f"ct-{job['container_id']}", job["command"], job["tty"])
    except (OSError, RuntimeError, KeyError, ValueError, http.client.HTTPException) as exc:
        log.warning("exec in container %s: %s", job["container_id"], exc)
        return ws.close(1011, str(exc)[:100].encode("ascii", "replace").decode())
    _sessions[s.id] = s
    log.info("exec %s in container %s starts", s.id[:12], job["container_id"])
    reader = threading.Thread(target=_input, args=(ws, s), daemon=True)
    reader.start()
    try:
        for which, data in s.output():
            ws.send(bytes([which]) + data)
        ws.send(bytes([END]) + json.dumps({"exit_code": s.exit_code()}).encode())
    except (ConnectionClosed, OSError, RuntimeError, ValueError, http.client.HTTPException) as exc:
        log.info("exec %s: the output ended: %s", s.id[:12], type(exc).__name__)
    finally:
        ws.close()
        reader.join(10)
        s.close()
        _sessions.pop(s.id, None)
        log.info("exec %s ends", s.id[:12])


def _tls() -> ssl.SSLContext | None:
    cert, key = os.getenv("CONSOLE_PROXY_CERT", "").strip(), os.getenv("CONSOLE_PROXY_KEY", "").strip()
    if not cert and not key:
        return None
    if not (cert and key):
        raise ValueError("console_proxy_cert and console_proxy_key go together")
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(cert, key)
    return context


def start(host: str, port: int = PORT):
    """Serve in the background. None, with the reason in the log, when that is not possible: the containers do not need it."""
    try:
        server = serve(lambda ws: _handle(ws, host), "0.0.0.0", port, ssl=_tls(), max_size=2 ** 20, compression=None, server_header=None)
    except (OSError, ValueError) as exc:
        log.error("no commands in containers on this node: %s", exc)
        return None
    threading.Thread(target=server.serve_forever, name="exec", daemon=True).start()
    return server


def stop() -> None:
    """Nothing that a user started goes on without its user."""
    for s in list(_sessions.values()):
        s.hang_up()
