"""Deleting a snapshot removes the object its stored path names. A consistency group snapshot names its members by
the group and volume ids (`snap-<cg8><vol8>`), not by the snapshot id the delete derives a name from."""
import pytest

from services.block_store_worker.app import main as w

CG_MEMBER_ID = "ba8ab57d-d879-4e8b-9ddf-c4334a7a0ee9-1eb0aa0d-9ed6-418e-b6a0-d2ed564602a1"
PLAIN_ID = "0b1c2d3e-1111-2222-3333-444455556666"


@pytest.fixture
def removed(monkeypatch):
    seen = []
    monkeypatch.setattr(w.lvm, "delete", lambda name: seen.append(("lvm", name)))
    monkeypatch.setattr(w.nfs, "delete", lambda name: seen.append(("nfs", name)))
    monkeypatch.setattr(w, "conductor_delete_snapshot", lambda sid: seen.append(("record", sid)))
    return seen


def test_an_lvm_snapshot_is_removed_by_the_name_in_its_path(removed):
    w.handle_delete_snapshot({"snapshot_id": CG_MEMBER_ID, "backend": "lvm", "path": "/dev/vg0/snap-ba8ab57d1eb0aa0d"})
    assert removed == [("lvm", "snap-ba8ab57d1eb0aa0d"), ("record", CG_MEMBER_ID)]


def test_an_nfs_snapshot_is_removed_by_the_file_in_its_path_without_the_qcow2_suffix(removed):
    w.handle_delete_snapshot({"snapshot_id": CG_MEMBER_ID, "backend": "nfs",
                              "path": "/var/lib/cloudx/volumes/snap-ba8ab57d1eb0aa0d.qcow2"})
    assert removed == [("nfs", "snap-ba8ab57d1eb0aa0d"), ("record", CG_MEMBER_ID)]


def test_a_snapshot_with_no_stored_path_is_removed_by_the_name_made_from_its_id(removed):
    w.handle_delete_snapshot({"snapshot_id": PLAIN_ID, "backend": "lvm"})
    w.handle_delete_snapshot({"snapshot_id": PLAIN_ID, "backend": "nfs", "path": ""})
    name = "snap-" + PLAIN_ID.replace("-", "")[:22]
    assert removed == [("lvm", name), ("record", PLAIN_ID), ("nfs", name), ("record", PLAIN_ID)]
