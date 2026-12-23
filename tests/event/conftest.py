import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth
from tests.stack import fresh_service


@pytest.fixture
def ev(monkeypatch, tmp_path):
    """event-api as a member of project p1. `ev.who` is the caller, `ev.bus(...)` an event of a service."""
    m = fresh_service("event", monkeypatch, tmp_path).main
    c = TestClient(m.app)
    c.m, c.who = m, {"sub": "u1", "project_id": "p1", "role": "member"}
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
    return c
