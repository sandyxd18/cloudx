"""Cold migration between backends goes through a temporary raw file. `rbd export` refuses to write to a file that exists, and
the file was created empty beforehand, so a Ceph -> LVM migration failed with "(17) File exists" (found on the lab)."""
import os

import pytest

from services.block_store_worker.app import main as worker
from services.block_store_worker.app.drivers import ceph, lvm

VOLUME_ID = "11111111-2222-3333-4444-555555555555"
NAME = "vol-111111112222333344445555"   # the standard object name every other operation looks a volume up by


@pytest.fixture
def seen(monkeypatch):
    seen = {"run": [], "updates": [], "tmp_existed": {}, "calls": []}

    def fake_run(cmd, **kw):
        seen["run"].append(cmd)
        if cmd[:2] == ["rbd", "export"]:
            seen["tmp_existed"]["export"] = os.path.exists(cmd[-1])
            with open(cmd[-1], "wb") as f:   # what the real rbd does once the path is free
                f.write(b"data")
        elif cmd[0] == "qemu-img":
            seen["tmp_existed"]["convert_source"] = os.path.exists(cmd[-2])

    monkeypatch.setattr(worker, "run", fake_run)
    monkeypatch.setattr(worker, "BLOCK_STORE_HOST", "stor01")
    monkeypatch.setattr(worker, "ISCSI_EXPORT", False)
    monkeypatch.setattr(lvm, "create", lambda name, size, **kw: seen["calls"].append(("lvm.create", name)))
    monkeypatch.setattr(lvm, "delete", lambda name: seen["calls"].append(("lvm.delete", name)))
    monkeypatch.setattr(ceph, "delete", lambda name: seen["calls"].append(("ceph.delete", name)))
    monkeypatch.setattr(worker, "conductor_update_volume", lambda vid, fields: seen["updates"].append(fields))
    return seen


def test_a_ceph_volume_is_exported_to_a_path_that_does_not_exist_yet_and_imported_into_lvm(seen):
    worker.handle_migrate_volume({"volume_id": VOLUME_ID, "name": "v", "backend": "ceph", "size_gb": 1, "target_host": "block_store@lvm#lvm"})

    assert seen["tmp_existed"]["export"] is False
    assert seen["tmp_existed"]["convert_source"] is True   # the exported data is what qemu-img reads
    assert seen["updates"][-1]["status"] == "available" and seen["updates"][-1]["backend"] == "lvm"
    assert seen["updates"][-1]["error_message"] is None


def test_the_temporary_file_is_gone_afterwards(seen):
    worker.handle_migrate_volume({"volume_id": VOLUME_ID, "name": "v", "backend": "ceph", "size_gb": 1, "target_host": "block_store@lvm#lvm"})

    exported = next(cmd[-1] for cmd in seen["run"] if cmd[:2] == ["rbd", "export"])
    assert not os.path.exists(exported) and not os.path.exists(os.path.dirname(exported))


CEPH_TO_LVM = {"volume_id": VOLUME_ID, "name": "v", "backend": "ceph", "size_gb": 1, "target_host": "block_store@lvm#lvm"}
LVM_TO_CEPH = {"volume_id": VOLUME_ID, "name": "v", "backend": "lvm", "size_gb": 1, "target_host": "block_store@ceph#ceph"}


def test_ceph_to_lvm_makes_the_lv_under_the_standard_name_and_the_record_follows_it(seen):
    worker.handle_migrate_volume(dict(CEPH_TO_LVM))

    assert ("lvm.create", NAME) in seen["calls"]
    update = seen["updates"][-1]
    assert update["path"].endswith("/" + NAME) and update["backend"] == "lvm" and update["host"] == "stor01"   # host: this node owns the LV now


def test_ceph_to_lvm_deletes_the_old_image_after_the_record_changed(seen):
    worker.handle_migrate_volume(dict(CEPH_TO_LVM))

    assert seen["calls"][-1] == ("ceph.delete", NAME) and seen["updates"]


def test_lvm_to_ceph_imports_under_the_standard_name_clears_the_host_and_deletes_the_old_lv(seen):
    worker.handle_migrate_volume(dict(LVM_TO_CEPH))

    assert ["rbd", "import", "--pool", worker.CEPH_POOL] == next(c for c in seen["run"] if c[:2] == ["rbd", "import"])[:4]
    assert next(c for c in seen["run"] if c[:2] == ["rbd", "import"])[-1] == NAME
    update = seen["updates"][-1]
    assert update["path"] == f"rbd:{worker.CEPH_POOL}/{NAME}" and update["backend"] == "ceph" and update["host"] is None
    assert seen["calls"][-1] == ("lvm.delete", NAME)


def test_a_source_that_cannot_be_deleted_is_only_a_warning_the_migration_still_counts(seen, monkeypatch):
    def refuse(name):
        raise RuntimeError("busy")

    monkeypatch.setattr(ceph, "delete", refuse)

    worker.handle_migrate_volume(dict(CEPH_TO_LVM))

    assert seen["updates"][-1]["status"] == "available" and seen["updates"][-1]["backend"] == "lvm" and seen["updates"][-1]["error_message"] is None


def test_a_copy_that_fails_leaves_the_old_volume_alone_and_removes_the_half_made_new_one(seen, monkeypatch):
    original = worker.run

    def failing_run(cmd, **kw):
        if cmd[0] == "qemu-img":
            raise RuntimeError("copy failed")
        return original(cmd, **kw)

    monkeypatch.setattr(worker, "run", failing_run)

    worker.handle_migrate_volume(dict(CEPH_TO_LVM))

    assert ("ceph.delete", NAME) not in seen["calls"]            # the data is still where it was
    assert ("lvm.delete", NAME) in seen["calls"]                 # the LV made for the copy is not left behind
    assert seen["updates"][-1]["status"] == "available" and "failed" in seen["updates"][-1]["error_message"]
    assert "backend" not in seen["updates"][-1]
