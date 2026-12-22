"""What a backend sends through the dashboard's origin is data: a page among it gets no scripts and no access to the login."""
import importlib

import pytest
from fastapi.testclient import TestClient
from shared import catalog

PAGE = b"<script>1</script>"


@pytest.fixture
def client(monkeypatch):
    dashboard = importlib.import_module("services.dashboard.app.main")
    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": "http://backend")

    class Resp:
        content = PAGE
        status_code = 200
        headers = {"content-type": "text/html", "content-security-policy": "script-src *"}

    class Http:
        async def get(self, *a, **k):
            return Resp()

        request = get

    monkeypatch.setattr(dashboard, "_http_client", Http())
    return TestClient(dashboard.app)


@pytest.mark.parametrize("path", ["/storage/b1/x.html", "/storage/b1/", "/storage/b1", "/api/object-store/buckets/b1/objects/x.html",
                                  "/api/key-manager/secrets/s1/payload"])
def test_a_page_from_a_backend_is_sandboxed(client, path):
    r = client.get(path)
    assert r.content == PAGE and r.headers["content-type"].startswith("text/html")
    assert r.headers.get_list("content-security-policy") == ["sandbox"]
    assert r.headers.get_list("x-content-type-options") == ["nosniff"]


def test_the_dashboard_itself_is_not_sandboxed(client):
    assert "content-security-policy" not in client.get("/servers").headers
