"""The worker's side of a cold migration (a detached volume to another backend): the copy is made under the standard name,
the record follows it, and only then is the old volume deleted. A copy that fails or is cancelled leaves the volume where it
was, `available`, with the reason. block-store's record says whether a cancel was asked for."""
import pytest

from services.block_store_worker.app import cold_copy
from services.block_store_worker.app import main as w
from shared.proc import Cancelled

VOLUME_ID = "11111111-2222-3333-4444-555555555555"
LV = "vol-111111112222333344445555"   # the standard object name every other operation looks a volume up by


@pytest.fixture
def seen(monkeypatch):
    seen = {"copies": [], "updates": [], "deleted": [], "qos": [], "record": {}}

    def fake_copy(source, path, target, lv, size_gb, key_id, cancelled, timeout):
        seen["copies"].append((source, path, target, lv, size_gb, key_id, timeout))
        seen["asked"] = cancelled()
        if seen.get("raise"):
            raise seen["raise"]
        return {"lvm": f"/dev/vg/{lv}", "ceph": f"rbd:pool/{lv}", "nfs": f"/srv/nfs/{lv}.qcow2"}[target]

    monkeypatch.setattr(cold_copy, "copy", fake_copy)
    monkeypatch.setattr(w, "BLOCK_STORE_HOST", "stor01")
    monkeypatch.setattr(w, "_delete_backing", lambda backend, vid: seen["deleted"].append((backend, vid)))
    monkeypatch.setattr(w, "_volume_record", lambda vid: dict(seen["record"], id=vid))
    monkeypatch.setattr(w.ceph, "set_qos", lambda name, **kw: seen["qos"].append((name, kw)))
    monkeypatch.setattr(w, "conductor_update_volume", lambda vid, fields: seen["updates"].append(fields))
    return seen


def args(source, target, **extra):
    return {"volume_id": VOLUME_ID, "name": "v", "backend": source, "path": f"/old/{source}", "size_gb": 2,
            "target_host": f"block_store@{target}#{target}", "target_backend": target, **extra}


@pytest.mark.parametrize("source,target,host", [("lvm", "nfs", None), ("nfs", "lvm", "stor01"), ("ceph", "nfs", None),
                                                ("nfs", "ceph", None), ("lvm", "ceph", None), ("ceph", "lvm", "stor01")])
def test_the_record_follows_the_copy_and_then_the_old_volume_goes(seen, source, target, host):
    w.handle_migrate_volume(args(source, target))

    [(src, path, tgt, lv, size_gb, key_id, timeout)] = seen["copies"]
    assert (src, path, tgt, lv, size_gb, key_id) == (source, f"/old/{source}", target, LV, 2, None)
    assert timeout == w._copy_seconds(2)
    [update] = seen["updates"]
    assert update["status"] == "available" and update["backend"] == target and update["host"] == host
    assert update["error_message"] is None and update["migration_cancel_requested_at"] is None
    assert LV in update["path"]
    assert seen["deleted"] == [(source, VOLUME_ID)]


def test_an_encrypted_volume_goes_with_its_key(seen):
    w.handle_migrate_volume(args("lvm", "nfs", encryption_key_id="key-1"))

    assert seen["copies"][0][5] == "key-1"


def test_a_message_from_an_older_api_names_the_target_only_in_the_host_string(seen):
    message = args("ceph", "lvm")
    del message["target_backend"]

    w.handle_migrate_volume(message)

    assert seen["copies"][0][2] == "lvm" and seen["updates"][0]["backend"] == "lvm"


@pytest.mark.parametrize("target", ["lvm", "", "iscsi"])
def test_the_same_backend_or_an_unknown_one_is_refused_without_a_copy(seen, target):
    w.handle_migrate_volume(args("lvm", target))

    assert seen["copies"] == [] and seen["deleted"] == []
    [update] = seen["updates"]
    assert update["status"] == "available" and "different backend" in update["error_message"] and "backend" not in update


def test_a_failed_copy_leaves_the_volume_where_it_was(seen):
    seen["raise"] = RuntimeError("I/O error")

    w.handle_migrate_volume(args("lvm", "nfs"))

    assert seen["deleted"] == []
    [update] = seen["updates"]
    assert update["status"] == "available" and "I/O error" in update["error_message"] and "nfs" in update["error_message"]
    assert "backend" not in update and "path" not in update


def test_a_cancelled_copy_says_so_and_leaves_the_volume_where_it_was(seen):
    seen["raise"] = Cancelled("qemu-img was cancelled")

    w.handle_migrate_volume(args("lvm", "nfs"))

    assert seen["deleted"] == []
    assert seen["updates"] == [{"status": "available", "error_message": "cold migration cancelled on request",
                                "migration_cancel_requested_at": None}]


def test_the_copy_reads_the_cancel_from_the_record(seen, monkeypatch):
    reads = []
    monkeypatch.setattr(w, "_volume_record", lambda vid: reads.append(vid) or
                        ({"migration_cancel_requested_at": "2026-12-16T10:00:00"} if len(reads) > 1 else {}))

    w.handle_migrate_volume(args("lvm", "nfs"))

    assert reads == [VOLUME_ID, VOLUME_ID] and seen["asked"] is True   # before the copy, then while it runs


def test_a_cancel_asked_before_the_copy_began_makes_no_copy(seen):
    seen["record"] = {"migration_cancel_requested_at": "2026-12-16T10:00:00"}

    w.handle_migrate_volume(args("lvm", "nfs"))

    assert seen["copies"] == [] and seen["deleted"] == []
    assert seen["updates"][-1]["error_message"] == "cold migration cancelled on request"


def test_an_unreadable_record_is_no_cancel(seen, monkeypatch):
    monkeypatch.setattr(w, "_volume_record", lambda vid: None)

    w.handle_migrate_volume(args("lvm", "nfs"))

    assert seen["asked"] is False and seen["updates"][-1]["backend"] == "nfs"


def test_a_ceph_target_takes_the_volume_types_limits(seen):
    w.handle_migrate_volume(args("nfs", "ceph", max_iops=500, max_throughput=40))

    assert seen["qos"] == [(LV, {"max_iops": 500, "max_throughput_mbps": 40})]


def test_an_old_volume_that_cannot_be_deleted_is_only_a_warning(seen, monkeypatch):
    def busy(backend, vid):
        raise RuntimeError("busy")

    monkeypatch.setattr(w, "_delete_backing", busy)

    w.handle_migrate_volume(args("ceph", "lvm"))

    assert seen["updates"][-1]["status"] == "available" and seen["updates"][-1]["error_message"] is None
