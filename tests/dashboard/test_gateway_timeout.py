"""The gateway waits as long for an API as nginx does in front of it (several servers in one request take their time)."""
import importlib

from fastapi.testclient import TestClient
from shared import catalog


def test_a_slow_api_call_is_waited_for(monkeypatch):
    dashboard = importlib.import_module("services.dashboard.app.main")
    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": "http://compute:8003")
    seen = {}

    class Http:
        async def request(self, **kw):
            seen.update(kw)
            return type("R", (), {"content": b"{}", "status_code": 201, "headers": {"content-type": "application/json"}})()

    monkeypatch.setattr(dashboard, "_http_client", Http())

    r = TestClient(dashboard.app).post("/api/compute/servers", json={"name": "web", "min_count": 3})

    assert r.status_code == 201 and seen["url"] == "http://compute:8003/servers"
    assert (seen["timeout"].read, seen["timeout"].connect) == (300, 60)
