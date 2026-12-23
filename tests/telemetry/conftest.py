from datetime import datetime, timedelta, timezone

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
