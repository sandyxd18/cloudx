"""Cold migration between backends goes through a temporary raw file. `rbd export` refuses to write to a file that exists, and
the file was created empty beforehand, so a Ceph -> LVM migration failed with "(17) File exists" (found on the lab)."""
import os

import pytest

from services.block_store_worker.app import main as worker
from services.block_store_worker.app.drivers import lvm

VOLUME_ID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def seen(monkeypatch):
    seen = {"run": [], "updates": [], "tmp_existed": {}}

    def fake_run(cmd, **kw):
        seen["run"].append(cmd)
        if cmd[:2] == ["rbd", "export"]:
            seen["tmp_existed"]["export"] = os.path.exists(cmd[-1])
            with open(cmd[-1], "wb") as f:   # what the real rbd does once the path is free
                f.write(b"data")
        elif cmd[0] == "qemu-img":
            seen["tmp_existed"]["convert_source"] = os.path.exists(cmd[-2])

    monkeypatch.setattr(worker, "run", fake_run)
    monkeypatch.setattr(lvm, "create", lambda name, size, **kw: None)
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
