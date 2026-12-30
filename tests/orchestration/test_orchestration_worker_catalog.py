from types import SimpleNamespace

import pytest
from services.orchestration_worker.app import main as w
from shared import catalog

@pytest.fixture(autouse=True)
def no_overrides(monkeypatch):
    for key in ("ORCHESTRATION_API_URL", "COMPUTE_API_URL", "TELEMETRY_API_URL", "LOAD_BALANCER_API_URL"):
        monkeypatch.delenv(key, raising=False)


def _hosts(monkeypatch, **hosts):
    def url(service, interface="internal"):
        if service not in hosts:
            raise catalog.CatalogError(f"cannot resolve service '{service}'")
        return hosts[service]

    monkeypatch.setattr(catalog, "url", url)


def test_calls_go_to_the_catalog_hosts(monkeypatch):
    _hosts(monkeypatch, orchestration="http://o:8013/", telemetry="http://t:8010")
    seen = []
    monkeypatch.setattr(w.requests, "get", lambda url, **kw: seen.append(url) or SimpleNamespace(
        status_code=200, json=lambda: [{"value": 7.0}]))
    w._get_scaling_groups()
    assert w._get_instance_cpu([{"server_id": "s1"}]) == [7.0]
    monkeypatch.setattr(w.requests, "post", lambda url, **kw: seen.append(url) or SimpleNamespace(status_code=200, json=lambda: {}))
    w._tend("g1")
    w._change({"id": "g1"}, "scale_out", "hot", 1, 95.0)
    assert seen[0] == "http://o:8013/scaling-groups?active_only=true"
    assert seen[1].startswith("http://t:8010/telemetry/metrics?instance_id=s1")
    assert "&since=20" in seen[1] and "%2B00%3A00" in seen[1]   # the last five minutes: an old value says nothing about now
    assert seen[2:] == ["http://o:8013/internal/scaling-groups/g1/tend", "http://o:8013/internal/scaling-groups/g1/change"]


def test_env_override_still_wins(monkeypatch):
    monkeypatch.setenv("ORCHESTRATION_API_URL", "http://override-host:1/")
    monkeypatch.setattr(catalog, "_catalog", lambda service: pytest.fail("the override must not consult the catalog"))
    seen = []
    monkeypatch.setattr(w.requests, "get", lambda url, **kw: seen.append(url) or SimpleNamespace(
        status_code=200, json=lambda: []))
    w._get_scaling_groups()
    assert seen == ["http://override-host:1/scaling-groups?active_only=true"]


def test_unresolvable_peers_behave_like_unreachable_ones(monkeypatch, caplog):
    _hosts(monkeypatch)
    monkeypatch.setattr(w.requests, "get", lambda *a, **k: pytest.fail("no request without a resolved URL"))
    assert w._get_scaling_groups() == []
    assert w._get_instance_cpu([{"server_id": "s1"}, {"server_id": "s2"}]) == []
    assert "cannot resolve service 'orchestration'" in caplog.text


