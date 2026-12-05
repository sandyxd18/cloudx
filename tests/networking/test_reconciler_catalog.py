import pytest
import requests
from services.networking.app import reconciler
from shared import catalog


def _capture(monkeypatch, name):
    seen = []

    class Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"networks": []}

    monkeypatch.setattr(requests, name, lambda url, **kw: seen.append(url) or Resp())
    return seen


def test_reconciler_reaches_networking_through_the_catalog(monkeypatch):
    monkeypatch.delenv("NETWORKING_API_URL", raising=False)
    asked = []
    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": asked.append(service) or "http://catalog-host:8001")
    seen = _capture(monkeypatch, "get")
    reconciler.reconcile_networks()
    assert asked == ["network"]
    assert seen == ["http://catalog-host:8001/networks"]


def test_reconciler_status_patch_goes_to_the_catalog_host(monkeypatch):
    monkeypatch.delenv("NETWORKING_API_URL", raising=False)
    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": "http://catalog-host:8001")
    seen = _capture(monkeypatch, "patch")
    reconciler._patch_network_status("n1", "ACTIVE")
    assert seen == ["http://catalog-host:8001/networks/n1"]


def test_reconciler_env_override_still_wins(monkeypatch):
    monkeypatch.setenv("NETWORKING_API_URL", "http://override-host:1")
    monkeypatch.setattr(catalog, "_catalog", lambda service: pytest.fail("the override must not consult the catalog"))
    seen = _capture(monkeypatch, "get")
    reconciler.reconcile_networks()
    assert seen == ["http://override-host:1/networks"]


def test_reconciler_survives_a_catalog_failure(monkeypatch, caplog):
    monkeypatch.delenv("NETWORKING_API_URL", raising=False)

    def down(service, interface="internal"):
        raise catalog.CatalogError(f"cannot resolve service '{service}'")

    monkeypatch.setattr(catalog, "url", down)
    reconciler.reconcile_networks()
    assert "cannot resolve service 'network'" in caplog.text


@pytest.mark.parametrize("kind,table", [("networks", "Logical_Switch"), ("routers", "Logical_Router")])
def test_the_reconciler_looks_up_the_ovn_object_by_its_ovn_name(monkeypatch, kind, table):
    # new networks and routers are named by id in OVN; looked up by name, they would be marked as missing
    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": "http://catalog-host:8001")
    rows = [{"id": "a", "name": "web", "ovn_name": f"x-{kind}-a", "status": "ACTIVE"},
            {"id": "b", "name": "old", "status": "ACTIVE"}]   # from a networking-api that shows no ovn_name
    monkeypatch.setattr(reconciler.requests, "get", lambda *a, **k: type("R", (), {
        "raise_for_status": lambda self: None, "json": lambda self: {kind: rows}})())
    asked = []
    monkeypatch.setattr(reconciler, "_ovn_exists", lambda t, name: asked.append((t, name)) or True)

    (reconciler.reconcile_networks if kind == "networks" else reconciler.reconcile_routers)()

    assert asked == [(table, f"x-{kind}-a"), (table, "old")]
