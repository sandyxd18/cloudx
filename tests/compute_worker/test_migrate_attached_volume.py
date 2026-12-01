"""The compute worker of the node that runs the server moves one attached data volume to its new volume (made by block-store
on the other backend) and reports the result to block-store's workers, which keep the record and delete the loser."""
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from services.compute_worker.app import libvirt_driver, volume_manager  # noqa: E402

VOLUME_ID = "11111111-2222-3333-4444-555555555555"


class FakeRpc:
    def __init__(self):
        self.casts = []

    def cast(self, queue, method, payload):
        self.casts.append((queue, method, payload))


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(volume_manager, "COMPUTE_HOST", "comp01")
    state = {"copies": [], "connects": [], "disconnects": [], "copy_error": None}

    def fake_connect(volume, rpc):
        state["connects"].append(volume)
        return Path(volume["path"]) if not volume["path"].startswith("rbd:") else volume["path"]

    def fake_copy(domain, target, dest, **kw):
        state["copies"].append((domain, target, str(dest), kw))
        if state["copy_error"]:
            raise state["copy_error"]

    monkeypatch.setattr(volume_manager, "connect", fake_connect)
    monkeypatch.setattr(volume_manager, "disconnect", lambda vid, host, rpc: state["disconnects"].append((vid, host)))
    monkeypatch.setattr(libvirt_driver, "block_copy", fake_copy)
    state["rpc"] = FakeRpc()
    return state


def payload(old=None, new=None):
    return {
        "id": "srv-1", "libvirt_domain_name": "mini-os-vm-1",
        "volume": {"volume_id": VOLUME_ID, "path": "/dev/vg/vol-1", "backend": "lvm", "host": "stor01", "target_dev": "sdc", **(old or {})},
        "new_volume": {"volume_id": VOLUME_ID, "path": "rbd:volumes/vol-1", "backend": "ceph", "host": None, **(new or {})},
    }


def test_the_disk_is_copied_to_the_new_volume_and_the_source_is_handed_back_for_deletion(env):
    volume_manager.migrate_attached_volume(payload(), env["rpc"])

    assert env["copies"][0][:3] == ("mini-os-vm-1", "sdc", "rbd:volumes/vol-1")
    [(queue, method, body)] = env["rpc"].casts
    assert (queue, method) == ("block-store.stor01", "finish_online_migration")   # the node that owns the old LV deletes it
    assert body["volume_id"] == VOLUME_ID and body["new"] == {"path": "rbd:volumes/vol-1", "backend": "ceph", "host": None}
    assert body["old"]["path"] == "/dev/vg/vol-1" and not body.get("keep_source")


def test_the_old_iscsi_session_is_closed_after_the_copy_when_the_old_volume_was_on_another_node(env):
    volume_manager.migrate_attached_volume(payload(), env["rpc"])

    assert env["disconnects"] == [(VOLUME_ID, "stor01")]   # stor01 is not comp01: it was reached over iSCSI


def test_a_local_old_volume_has_no_session_to_close(env):
    volume_manager.migrate_attached_volume(payload(old={"host": "comp01"}), env["rpc"])

    assert env["disconnects"] == []


def test_a_new_lvm_volume_on_another_node_is_logged_in_before_the_copy(env):
    volume_manager.migrate_attached_volume(payload(
        old={"backend": "ceph", "path": "rbd:volumes/vol-1", "host": None},
        new={"backend": "lvm", "path": "/dev/vg/vol-1", "host": "stor02"}), env["rpc"])

    assert env["connects"][0]["host"] == "stor02"
    assert env["disconnects"] == []   # the old one is an RBD image: nothing to log out of
    assert env["rpc"].casts[0][0] == "block-store"   # an RBD image has no home node: any worker deletes it


def test_the_limits_of_the_volume_type_go_to_the_new_definition(env):
    volume_manager.migrate_attached_volume(payload(old={"max_iops": 300, "max_throughput": 10}), env["rpc"])

    assert env["copies"][0][3]["max_iops"] == 300 and env["copies"][0][3]["max_throughput"] == 10


def test_a_failed_copy_tells_block_store_to_delete_the_new_volume_and_keeps_the_old_one(env):
    env["copy_error"] = None
    env["copy_error"] = libvirt_driver.MigrationError("did not catch up")

    volume_manager.migrate_attached_volume(payload(new={"backend": "lvm", "path": "/dev/vg/vol-1", "host": "stor02"}), env["rpc"])

    [(queue, method, body)] = env["rpc"].casts
    assert (queue, method) == ("block-store.stor02", "abort_online_migration")
    assert "did not catch up" in body["error"] and body["old"]["path"] == "/dev/vg/vol-1"
    assert env["disconnects"] == [(VOLUME_ID, "stor02")]   # the session to the new LV is closed before it is deleted


def test_a_failure_after_the_pivot_keeps_both_volumes_and_says_so(env):
    env["copy_error"] = libvirt_driver.AfterPivotError("config busy")

    volume_manager.migrate_attached_volume(payload(), env["rpc"])

    [(queue, method, body)] = env["rpc"].casts
    assert method == "finish_online_migration" and body["keep_source"] is True and "config busy" in body["warning"]
    assert env["disconnects"] == []   # the guest may be writing through the new path and the old one is still in its saved definition


def test_a_missing_domain_name_is_refused_before_anything_is_touched(env):
    bad = payload()
    del bad["libvirt_domain_name"]

    with pytest.raises(RuntimeError, match="libvirt domain"):
        volume_manager.migrate_attached_volume(bad, env["rpc"])

    assert env["connects"] == [] and env["rpc"].casts == []


def test_the_cast_handler_tells_block_store_when_the_migration_cannot_even_start(monkeypatch):
    from services.compute_worker.app import main as worker_main

    rpc = FakeRpc()
    monkeypatch.setattr(worker_main, "_rpc", rpc)
    bad = payload(new={"backend": "lvm", "path": "/dev/vg/vol-1", "host": "stor02"})
    del bad["libvirt_domain_name"]

    worker_main.handle_migrate_attached_volume(bad)   # must not raise: the volume would stay `migrating` for ever

    [(queue, method, body)] = rpc.casts
    assert (queue, method) == ("block-store.stor02", "abort_online_migration") and "libvirt domain" in body["error"]
    assert worker_main.HANDLERS["migrate_attached_volume"] is worker_main.handle_migrate_attached_volume


def test_the_cast_handler_runs_a_normal_migration(monkeypatch, env):
    from services.compute_worker.app import main as worker_main

    monkeypatch.setattr(worker_main, "_rpc", env["rpc"])

    worker_main.handle_migrate_attached_volume(payload())

    assert env["rpc"].casts[0][1] == "finish_online_migration"
