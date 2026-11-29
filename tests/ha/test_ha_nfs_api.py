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
    monkeypatch.setattr(a, "call", lambda svc, method, path, body=None: a.answers[(method, path)])
    return a


def test_an_nfs_volume_has_no_host_but_counts_as_shared_storage(api):
    api.answers[("GET", "/volumes")] = {"items": [
        volume("a", backend="nfs"), volume("b", host="n2"), volume("c", host=None), volume("d", sid="other", backend="nfs"),
        volume("e", backend="NFS")]}
    assert api.server_volume_hosts("s1") == [SHARED_NFS, "n2", None, SHARED_NFS]  # an LVM volume with no host stays unknown
