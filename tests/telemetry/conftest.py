import http.server
import threading
from datetime import datetime, timedelta, timezone
from json import loads
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth
from tests.stack import fresh_service

INTERNAL = {"X-Internal-Token": "service-token"}


@pytest.fixture
def tm(monkeypatch, tmp_path):
    """telemetry-api as a member of p1. `tm.put` stores a sample as a collector does, `tm.sweep(at)` folds and cleans."""
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    monkeypatch.setenv("INTERNAL_TOKEN", "service-token")
    m = fresh_service("telemetry", monkeypatch, tmp_path)
    c = TestClient(m.main.app)
    c.m, c.who = m, {"sub": "u1", "project_id": "p1", "role": "member"}
    m.main.app.dependency_overrides[require_auth] = lambda: c.who
    c.now = datetime.now(timezone.utc)
    c.ago = lambda **kw: c.now - timedelta(**kw)

    def put(rid="s1", at=None, project="p1", kind="server", **metrics):
        r = c.post("/telemetry/samples", headers=INTERNAL, json=[{"resource_type": kind, "resource_id": rid, "project_id": project,
                                                                  "timestamp": (at or c.now).isoformat(), "metrics": metrics}])
        assert r.status_code == 201, r.text
        return r.json()["ingested"]
    c.put_sample = put
    c.read = lambda path, **q: c.get(f"/telemetry/{path}", params=q).json()
    c.sweep = lambda at=None: m.store.sweep_once(at or c.now)
    return c


@pytest.fixture
def peers(tm, monkeypatch):
    """The other services that an alarm asks. `groups`: {id: (project, servers)}; `down`: services that do not answer; `answer`: what is said to a
    request that changes something, `sent` those requests."""
    from shared import catalog
    p = SimpleNamespace(groups={}, topics={"news": ("t1", "p1")}, down=set(), sent=[], answer=(201, {}))

    def request(method, service, path, headers=None, json=None, timeout=None):
        if service in p.down:
            raise catalog.requests.ConnectionError("down")
        claims = headers.get("X-Caller-Claims")
        project = loads(claims)["project_id"] if claims else None
        reply = lambda status, body=None: SimpleNamespace(status_code=status, ok=status < 400, json=lambda: body, text=str(body))   # noqa: E731
        if method == "POST":
            p.sent.append((service, path, project, json))
            return reply(*(p.answer.pop(0) if isinstance(p.answer, list) else p.answer))
        ref = path.split("/")[2]
        if service == "orchestration" and ref in p.groups and p.groups[ref][0] == project:
            return reply(200, [{"server_id": s, "status": "active"} for s in p.groups[ref][1]])
        for name, (tid, owner) in p.topics.items():
            if service == "messaging" and ref in (name, tid) and owner == project:
                return reply(200, {"id": tid, "name": name, "project_id": owner})
        return reply(404, {"detail": "not found"})
    monkeypatch.setattr(tm.m.targets.catalog, "request", request)
    return p


@pytest.fixture
def hook(tm, monkeypatch):
    """An HTTP server that gets the webhooks: `hook.got` has (headers, raw body); `hook.status` is what it answers."""
    monkeypatch.setenv("OUTBOUND_ALLOWED_NETWORKS", "127.0.0.0/8")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            h.got.append((self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(h.status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a): pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    h = SimpleNamespace(got=[], status=200, url=f"http://127.0.0.1:{server.server_port}/x")
    yield h
    server.shutdown()
    server.server_close()
