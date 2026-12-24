import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth, require_internal
from tests.stack import fresh_service


@pytest.fixture
def dns(monkeypatch, tmp_path):
    """The API as a member of p1; `who` is the token, `m` finds names in its modules, `events` is what it sent."""
    monkeypatch.setenv("DNS_PLATFORM_DOMAIN", "cloud.lab")
    m = fresh_service("dns", monkeypatch, tmp_path)
    with m.SessionLocal() as db:
        m.seed(db)
    who = {"project_id": "p1", "role": "member"}
    app = m.main.app
    app.dependency_overrides[require_auth] = lambda: who
    app.dependency_overrides[require_internal] = lambda: None
    monkeypatch.setattr(m.requests, "get", lambda *a, **k: (_ for _ in ()).throw(m.requests.ConnectionError("down")))
    c = TestClient(app)
    c.who, c.m, c.events = who, m, []
    monkeypatch.setattr(m.access, "publish_event", lambda kind, payload: c.events.append((kind, payload)))
    return c


@pytest.fixture
def quota(dns, monkeypatch):
    """Limits of every project: quota(max_recordsets=3)."""
    def set_limits(**limits):
        class R:
            raise_for_status = staticmethod(lambda: None)
            json = staticmethod(lambda: limits)
        monkeypatch.setattr(dns.m.requests, "get", lambda *a, **k: R)
    return set_limits
