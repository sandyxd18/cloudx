import http.server
import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth
from tests.stack import fresh_service


@pytest.fixture
def ev(monkeypatch, tmp_path):
    """event-api as a member of project p1. `ev.who` is the caller, `ev.bus(...)` an event of a service."""
    service = fresh_service("event", monkeypatch, tmp_path)
    m = service.main
    c = TestClient(m.app)
    c.m, c.w, c.who = m, service.webhooks, {"sub": "u1", "project_id": "p1", "role": "member"}
    m.app.dependency_overrides[require_auth] = lambda: c.who

    def bus(type="volume.update", id=None, at=None, **payload):
        msg = {"type": type, "payload": {"volume_id": "v1", "project_id": "p1", **payload},
               "timestamp": (at or datetime.now(timezone.utc)).timestamp()}
        if id:
            msg["id"] = id
        m._on_bus_event(msg, json.dumps(msg).encode())
    c.bus = bus
    c.logs = lambda *pairs, **q: c.get("/events/logs", params=[*pairs, *q.items()]).json()
    c.ago = lambda **kw: datetime.now(timezone.utc) - timedelta(**kw)
    real, ahead = c.w.now, [0]
    monkeypatch.setattr(c.w, "now", lambda: real() + timedelta(seconds=ahead[0]))

    def at(seconds):
        """Move the clock of the sender."""
        ahead[0] = seconds
    c.at = at
    return c


@pytest.fixture
def hook(ev, monkeypatch):
    """An HTTP server that gets the webhooks. `hook.got` has (path, headers, raw body); `hook.status` is what it answers."""
    monkeypatch.setenv("OUTBOUND_ALLOWED_NETWORKS", "127.0.0.0/8")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            hook.got.append((self.path, self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(hook.status)
            if hook.status == 302:
                self.send_header("Location", hook.url + "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a): pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    hook = SimpleNamespace(got=[], status=200, url=f"http://127.0.0.1:{server.server_port}", run=ev.w.run_once)
    hook.said = lambda: [json.loads(raw) for _, _, raw in hook.got]

    def subscribe(code=201, **fields):
        r = ev.post("/events/subscriptions", json={"name": "n", "endpoint_url": hook.url + "/in", "event_types": ["*"], **fields})
        assert r.status_code == code, r.text
        return r.json()
    hook.subscribe = subscribe
    yield hook
    server.shutdown()
    server.server_close()
