"""The ha-api client of the block-store: what it makes of an NFS volume."""
import pytest

from services.ha.app import monitor
from shared.ha_logic import SHARED_NFS


def volume(vid, sid="s1", host=None, backend="lvm"):
    return {"id": vid, "attached_to_server_id": sid, "host": host, "backend": backend}


@pytest.fixture
def api(monkeypatch):
    a = monitor.Api()
    a.answers = {}
    monkeypatch.setattr(a, "call", lambda svc, method, path, body=None, timeout=10: a.answers[(method, path)])
    return a


def test_an_nfs_volume_has_no_host_but_counts_as_shared_storage(api):
    api.answers[("GET", "/volumes")] = {"items": [
        volume("a", backend="nfs"), volume("b", host="n2"), volume("c", host=None), volume("d", sid="other", backend="nfs"),
        volume("e", backend="NFS")]}
    assert api.server_volume_hosts("s1") == [SHARED_NFS, "n2", None, SHARED_NFS]  # an LVM volume with no host stays unknown


@pytest.fixture
def sent(monkeypatch):
    """An Api whose call() records (method, path, body) and answers from `answers`."""
    a = monitor.Api()
    a.log, a.answers = [], {}

    def call(svc, method, path, body=None, timeout=10):
        a.log.append((method, path, body))
        return a.answers[(method, path)]

    monkeypatch.setattr(a, "call", call)
    return a


def test_fence_sends_the_node_address(sent):
    sent.answers[("POST", "/internal/fence")] = {"results": {"v1": "ok"}}

    assert sent.fence("iqn.x", ["v1"], "172.20.0.178") == {}

    assert sent.log == [("POST", "/internal/fence", {"initiator_iqn": "iqn.x", "volume_ids": ["v1"], "node_address": "172.20.0.178"})]


def test_fence_without_an_address_sends_the_request_it_always_sent(sent):
    sent.answers[("POST", "/internal/fence")] = {"results": {"v1": "no-fence"}}

    assert sent.fence("iqn.x", ["v1"]) == {"v1": "no-fence"}

    assert sent.log == [("POST", "/internal/fence", {"initiator_iqn": "iqn.x", "volume_ids": ["v1"]})]


def test_a_no_client_result_is_not_a_failure(sent):
    sent.answers[("POST", "/internal/fence")] = {"results": {"v1": "no-client", "v2": "ok"}}

    assert sent.fence("", ["v1", "v2"], "172.20.0.178") == {"v1": "no-client"}


def test_an_error_result_for_an_nfs_volume_is_a_failure(sent):
    sent.answers[("POST", "/internal/fence")] = {"results": {"v1": "error: no consumer on block-store.ceph01"}}

    with pytest.raises(monitor.Failure, match="fence failed"):
        sent.fence("", ["v1"], "172.20.0.178")


def test_unfence_posts_the_address(sent):
    sent.answers[("POST", "/internal/unfence")] = {"result": "ok"}

    assert sent.unfence("172.20.0.178") == "ok"

    assert sent.log == [("POST", "/internal/unfence", {"address": "172.20.0.178"})]


def test_refence_sends_the_address_and_returns_the_result(sent):
    sent.answers[("POST", "/internal/refence")] = {"result": "no-client"}

    assert sent.refence("172.20.0.178") == "no-client"

    assert sent.log == [("POST", "/internal/refence", {"address": "172.20.0.178"})]


def test_a_fence_may_take_as_long_as_block_store_gives_its_workers(monkeypatch):
    seen = []

    class Answer:
        status_code, content = 200, b"{}"
        json = staticmethod(lambda: {"results": {}})

    monkeypatch.setattr(monitor.catalog, "url", lambda name: "http://x")
    monkeypatch.setattr(monitor.requests, "request", lambda method, url, timeout, **kw: seen.append(timeout) or Answer())
    monitor.Api().fence("iqn.x", ["v1", "v2", "v3"])
    assert seen == [100]
