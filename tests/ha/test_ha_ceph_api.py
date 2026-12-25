"""The ha-api client of the block-store: what it makes of a Ceph volume and of the answers of the fence call."""
import pytest

from services.ha.app import monitor
from shared.ha_logic import SHARED_CEPH


def volume(vid, sid="s1", host=None, backend="lvm"):
    return {"id": vid, "attached_to_server_id": sid, "host": host, "backend": backend}


@pytest.fixture
def api(monkeypatch):
    a = monitor.Api()
    a.answers = {}
    monkeypatch.setattr(a, "call", lambda svc, method, path, body=None, timeout=10: a.answers[(method, path)])
    return a


def test_a_ceph_volume_has_no_host_but_counts_as_shared_storage(api):
    api.answers[("GET", "/volumes")] = {"items": [
        volume("a", backend="ceph"), volume("b", host="n2"), volume("c", host=None), volume("d", sid="other", host="n9"),
        volume("e", backend="Ceph")]}
    assert api.server_volume_hosts("s1") == [SHARED_CEPH, "n2", None, SHARED_CEPH]  # an LVM volume with no host stays unknown


def test_fence_without_a_client_to_cut_off_is_reported_not_raised(api):
    api.answers[("POST", "/internal/fence")] = {"results": {"a": "ok", "b": "no-watcher"}}
    assert api.fence("", ["a", "b"]) == {"b": "no-watcher"}


def test_fence_with_every_volume_cut_off_reports_nothing(api):
    api.answers[("POST", "/internal/fence")] = {"results": {"a": "ok"}}
    assert api.fence("iqn.x", ["a"]) == {}


def test_a_fence_error_still_raises(api):
    api.answers[("POST", "/internal/fence")] = {"results": {"a": "ok", "b": "error: boom", "c": "no-watcher"}}
    with pytest.raises(monitor.Failure, match="b"):
        api.fence("iqn.x", ["a", "b", "c"])


def test_an_nfs_volume_with_nothing_to_cut_off_is_reported_not_raised(api):
    api.answers[("POST", "/internal/fence")] = {"results": {"a": "ok", "b": "no-fence", "c": "no-watcher"}}
    assert api.fence("", ["a", "b", "c"]) == {"b": "no-fence", "c": "no-watcher"}


def test_a_failed_fence_says_whether_something_was_cut_off(api, monkeypatch):
    for results, cut in (({"a": "ok", "b": "error: x"}, True), ({"a": "no-watcher", "b": "error: x"}, False)):
        api.answers[("POST", "/internal/fence")] = {"results": results}
        with pytest.raises(monitor.Failure) as exc:
            api.fence("iqn.x", ["a", "b"])
        assert exc.value.cut is cut

    def no_answer(*a, **k):
        raise monitor.requests.ReadTimeout("no answer")
    monkeypatch.setattr(api, "call", no_answer)
    with pytest.raises(monitor.Failure) as exc:   # it may have been cut off all the same
        api.fence("iqn.x", ["a"])
    assert exc.value.cut


@pytest.mark.parametrize("body, said", [({"detail": {"message": "No valid host was found", "detail": "x"}}, "No valid host was found"),
                                        ({"detail": "server is locked"}, "server is locked"), ("<html>Bad gateway</html>", "the compute service answered 409")])
def test_a_refusal_is_told_in_the_words_of_the_service(monkeypatch, body, said):
    """The owner of a server reads it in the recovery and in the event: no path, no JSON."""
    class Answer:
        status_code, content = 409, b"x"
        text = str(body)

        def json(self):
            if isinstance(body, str):
                raise ValueError("no JSON")
            return body
    monkeypatch.setattr(monitor.catalog, "url", lambda name: "http://c")
    monkeypatch.setattr(monitor.requests, "request", lambda *a, **k: Answer())
    with pytest.raises(monitor.Failure) as exc:
        monitor.Api().evacuate("s1")
    assert str(exc.value) == said
