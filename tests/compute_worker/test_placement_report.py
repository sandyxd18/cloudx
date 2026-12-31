"""The node tells placement every few seconds that it is there and how busy it is."""
import pytest

pytest.importorskip("fastapi")
from services.compute_worker.app import main   # noqa: E402


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setenv("PLACEMENT_API_URL", "http://placement:8006")
    monkeypatch.setattr(main.requests, "post", lambda url, **kw: out.append((url, kw["json"])))
    monkeypatch.setattr(main.libvirt_driver, "get_all_domain_states", lambda: {"a": "RUNNING", "b": "SHUTOFF", "c": "RUNNING"})
    return out


def test_it_says_how_busy_the_node_is(sent):
    main.report_to_placement()
    (url, body), = sent
    assert url == f"http://placement:8006/internal/resource_providers/{main.COMPUTE_HOST}/heartbeat"
    assert body["host"] == main.COMPUTE_HOST and body["running_vms"] == 2
    assert 0 < body["memory_mb_used"] < body["memory_mb_total"] and 0 <= body["cpu_percent_used"] <= 100


def test_a_node_whose_libvirt_does_not_answer_reports_nothing(sent, monkeypatch):
    def gone():
        raise RuntimeError("libvirtd away")
    monkeypatch.setattr(main.libvirt_driver, "get_all_domain_states", gone)
    main.report_to_placement()   # and does not raise
    assert sent == []


def test_placement_that_is_away_hurts_nobody(sent, monkeypatch):
    def down(*a, **k):
        raise OSError("down")
    monkeypatch.setattr(main.requests, "post", down)
    main.report_to_placement()
