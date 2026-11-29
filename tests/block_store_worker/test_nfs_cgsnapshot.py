"""A consistency group snapshot takes a snapshot of each NFS volume, as it does for LVM and Ceph volumes."""
import pytest

from services.block_store_worker.app import main as w


@pytest.fixture
def seen(monkeypatch):
    calls = []
    monkeypatch.setattr(w.nfs, "snapshot", lambda lv, snap, gb: calls.append(("nfs-snap", lv)) or f"/mnt/{snap}.qcow2")
    monkeypatch.setattr(w._rpc, "cast", lambda svc, op, args: calls.append((op, args.get("status"), args.get("backend"))))
    return calls


def args(*vols):
    return {"cgsnapshot_id": "cg-12345678", "volumes": list(vols)}


def vol(vid, path):
    return {"volume_id": vid, "name": vid, "backend": "nfs", "size_gb": 2, "path": path}


def test_an_nfs_volume_is_snapshotted_by_its_name_without_the_qcow2_suffix(seen):
    w.handle_create_cgsnapshot(args(vol("v-aaaaaaaa", "/var/lib/cloudx/volumes/vol-abc.qcow2")))
    assert ("nfs-snap", "vol-abc") in seen
    assert ("create_snapshot_record", "available", "nfs") in seen
    assert ("update_cgsnapshot", "available", None) in seen


def test_a_group_with_an_unknown_backend_volume_still_ends_in_error(seen):
    bad = vol("v-bbbbbbbb", "")
    bad["backend"] = "floppy"
    w.handle_create_cgsnapshot(args(vol("v-aaaaaaaa", "/x/vol-abc.qcow2"), bad))
    assert ("update_cgsnapshot", "error", None) in seen
