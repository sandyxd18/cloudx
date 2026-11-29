"""A snapshot of an NFS volume: the volume path ends in .qcow2, which the driver adds itself."""
import pytest

from services.block_store_worker.app import main as w


@pytest.fixture
def seen(monkeypatch):
    calls = []
    monkeypatch.setattr(w.nfs, "snapshot", lambda lv, snap, gb: calls.append(("nfs-snap", lv)) or f"/mnt/{snap}.qcow2")
    monkeypatch.setattr(w, "conductor_update_snapshot", lambda sid, f: calls.append(("update", f["status"])))
    monkeypatch.setattr(w, "conductor_mark_snapshot_error", lambda sid, msg: calls.append(("error", msg)))
    return calls


def test_the_nfs_driver_gets_the_volume_name_without_the_qcow2_suffix(seen):
    w.handle_create_snapshot({"snapshot_id": "s-1", "volume_path": "/var/lib/cloudx/volumes/vol-abc.qcow2", "backend": "nfs"})
    assert ("nfs-snap", "vol-abc") in seen
    assert ("update", "available") in seen
