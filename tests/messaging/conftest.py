import http.server
import json
import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth
from tests.stack import fresh_service


@pytest.fixture
def mq(monkeypatch, tmp_path):
    """The API as project p1. `mq.who` is the caller, `mq.limits` what auth-api answers, `mq.at(seconds)` moves the clock."""
    m = fresh_service("messaging", monkeypatch, tmp_path)
    c = TestClient(m.main.app, raise_server_exceptions=False)
    c.m, c.who, c.limits, c.asked = m, {"project_id": "p1", "role": "member"}, {}, []
    m.main.app.dependency_overrides[require_auth] = lambda: c.who

    class Answer:
        def raise_for_status(self): pass
        def json(self): return c.limits
    monkeypatch.setattr(m.quota.requests, "get", lambda url, **kw: c.asked.append(url) or Answer())
    monkeypatch.setattr(m.quota, "KEPT", 0)
    real, ahead = m.models.now, [0]
    for module in (m.models, m.store, m.main, m.topics, m.webhooks):
        monkeypatch.setattr(module, "now", lambda: real() + timedelta(seconds=ahead[0]))

    def at(seconds):
        ahead[0] = seconds
    c.at = at

    def queue(name="jobs", **settings):
        r = c.put(f"/queues/{name}", json=settings)
        assert r.status_code == 201, r.text
        return r.json()
    c.queue = queue

    def topic(name="news", **settings):
        r = c.put(f"/topics/{name}", json=settings)
        assert r.status_code == 201, r.text
        return r.json()
    c.topic = topic

    def subscribe(topic="news", **fields):
        r = c.post(f"/topics/{topic}/subscriptions", json=fields)
        assert r.status_code == 201, r.text
        return r.json()
    c.subscribe = subscribe
    c.publish = lambda *bodies, topic="news": c.post(f"/topics/{topic}/messages", json={"messages": [{"body": b} for b in bodies]})

    def post(*bodies, q="jobs", **fields):
        return c.post(f"/queues/{q}/messages", json={"messages": [{"body": b, **fields} for b in bodies]})
    c.push = post

    def bodies(q="jobs"):
        return [m["body"] for m in c.get(f"/queues/{q}/messages?limit=50").json()["items"]]
    c.bodies = bodies
    c.take = lambda q="jobs", **kw: c.post(f"/queues/{q}/claims", params=kw).json()
    c.stats = lambda q="jobs": c.get(f"/queues/{q}/stats").json()

    def counters(q="jobs"):
        """What the queue says it holds, after a check that this is what is there."""
        with m.SessionLocal() as db:
            row = db.scalar(m.select(m.Queue).where(m.Queue.name == q))
            real = db.execute(m.select(m.func.count(), m.func.coalesce(m.func.sum(m.Message.size), 0)).where(m.Message.queue_id == row.id)).one()
            assert (row.message_count, row.bytes) == tuple(real)
            return tuple(real)
    c.counters = counters
    return c


@pytest.fixture
def hook(mq, monkeypatch):
    """An HTTP server that gets the webhooks. `hook.got` has (path, headers, raw body); `hook.status` is what it answers, or a function."""
    monkeypatch.setenv("OUTBOUND_ALLOWED_NETWORKS", "127.0.0.0/8")

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            hook.got.append((self.path, self.headers, self.rfile.read(int(self.headers["Content-Length"]))))
            status = hook.status() if callable(hook.status) else hook.status
            self.send_response(status)
            if status == 302:
                self.send_header("Location", hook.url + "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a): pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    hook = SimpleNamespace(got=[], status=200, url=f"http://127.0.0.1:{server.server_port}")
    hook.run = mq.m.webhooks.run_once
    hook.bodies = lambda: [json.loads(raw)["body"] for _, _, raw in hook.got]
    yield hook
    server.shutdown()
    server.server_close()
