"""GET /servers/{ref}/migration-candidates asks placement for the compute nodes as a service (the internal token), not as the user."""
import importlib

from tests.compute import test_catalog_failures
from tests.compute.test_catalog_failures import PEERS

api, _server = test_catalog_failures.api, test_catalog_failures._server


class Answer:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        return self._body


def test_the_nodes_come_from_placement_with_the_internal_token_and_the_own_host_is_left_out(api, monkeypatch):
    svc, client, _, _ = api
    for key in PEERS:
        monkeypatch.setenv(key, "http://peer.test:1")
    monkeypatch.setenv("INTERNAL_TOKEN", "service-token")
    _server(svc, "ACTIVE")
    actions = importlib.import_module("services.compute.app.routers.server_actions")
    seen = {}

    def fake_get(url, headers=None, timeout=None):
        seen["url"], seen["headers"] = url, headers
        return Answer(200, {"compute_nodes": [{"host": "node-1"}, {"host": "node-2"}, {"host": "node-3", "status": "down"}]})

    monkeypatch.setattr(actions.requests, "get", fake_get)

    r = client.get("/servers/srv1/migration-candidates")

    assert r.status_code == 200, r.text
    assert r.json() == {"current_host": "node-1", "candidates": [{"host": "node-2"}]}
    assert seen["url"].endswith("/compute_nodes")
    assert seen["headers"] == {"X-Internal-Token": "service-token"}
