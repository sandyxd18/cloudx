"""Objects pass through the dashboard piece by piece, with the headers that matter in both directions."""
import importlib

import httpx
import pytest
from fastapi.testclient import TestClient
from shared import catalog


@pytest.fixture
def d(monkeypatch):
    dashboard = importlib.import_module("services.dashboard.app.main")
    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": f"http://{service}:1")
    seen = type("Seen", (), {"requests": [], "held": 0})()

    async def pieces():
        for _ in range(3):
            yield b"x" * 10

    async def answer(request):
        seen.requests.append((request, b"".join([c async for c in request.stream])))
        if request.url.path.endswith("/gone"):
            raise httpx.ConnectError("no route to http://object-store:1")
        return httpx.Response(206, headers={"content-range": "bytes 0-29/99", "content-length": "30", "etag": '"e"', "connection": "close",
                                            "content-type": "text/plain"}, content=pieces())

    monkeypatch.setattr(dashboard, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    seen.client = TestClient(dashboard.app)
    return seen


@pytest.mark.parametrize("path", ["/storage/b1/k", "/api/object-store/buckets/b1/objects/k"])
def test_a_download_is_passed_on(d, path):
    r = d.client.get(path, headers={"Range": "bytes=0-29", "If-None-Match": '"x"', "Cookie": "a=b", "X-Internal-Token": "t"})

    assert (r.status_code, r.content) == (206, b"x" * 30)
    assert (r.headers["content-range"], r.headers["etag"], r.headers["content-length"]) == ("bytes 0-29/99", '"e"', "30")
    sent = d.requests[0][0]
    assert str(sent.url) == "http://object-store:1/buckets/b1/objects/k"
    assert sent.headers["range"] == "bytes=0-29" and sent.headers["if-none-match"] == '"x"'
    assert "cookie" not in sent.headers and "x-internal-token" not in sent.headers


def test_an_upload_is_passed_on_with_its_length_and_metadata(d):
    r = d.client.put("/api/object-store/buckets/b1/objects/a%2Fb%20c%23d", content=b"y" * 100,
                     headers={"Content-Type": "image/png", "X-Object-Meta-Colour": "red", "X-Delete-After": "60", "Authorization": "Bearer t"})
    assert r.status_code == 206
    sent, body = d.requests[0]
    assert body == b"y" * 100 and sent.method == "PUT" and sent.headers["content-length"] == "100" and "transfer-encoding" not in sent.headers
    assert (sent.headers["content-type"], sent.headers["x-object-meta-colour"], sent.headers["x-delete-after"], sent.headers["authorization"]) == \
        ("image/png", "red", "60", "Bearer t")
    assert sent.url.raw_path == b"/buckets/b1/objects/a/b%20c%23d"


def test_head_has_no_body(d):
    r = d.client.head("/storage/b1/k")
    assert r.status_code == 206 and r.content == b"" and d.requests[0][0].method == "HEAD"


def test_a_backend_that_is_away_is_a_502_without_its_address(d):
    for path in ("/storage/b1/gone", "/api/object-store/buckets/b1/objects/gone"):
        r = d.client.get(path)
        assert r.status_code == 502 and "object-store:1" not in r.text


def test_the_query_is_kept(d):
    d.client.get("/api/object-store/buckets/b1/objects?prefix=a%26b&limit=5")
    assert d.requests[0][0].url.query == b"prefix=a%26b&limit=5"
