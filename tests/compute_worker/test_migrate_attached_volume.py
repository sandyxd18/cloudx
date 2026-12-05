"""The compute worker of the node that runs the server moves one attached data volume to its new volume (made by block-store
on the other backend) and reports the result to block-store's workers, which keep the record and delete the loser."""
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from services.compute_worker.app import libvirt_driver, volume_manager  # noqa: E402

VOLUME_ID = "11111111-2222-3333-4444-555555555555"
IQN = "iqn.2026-10.io.cloudx:vol-111111112222333344445555"
OLD_PORTAL, NEW_PORTAL = "192.168.10.11:3260", "192.168.10.12:3260"
OLD_DEVICE = f"/dev/disk/by-path/ip-{OLD_PORTAL}-iscsi-{IQN}-lun-0"
NEW_DEVICE = f"/dev/disk/by-path/ip-{NEW_PORTAL}-iscsi-{IQN}-lun-0"


class FakeRpc:
    def __init__(self):
        self.casts = []

    def cast(self, queue, method, payload):
        self.casts.append((queue, method, payload))


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(volume_manager, "JOURNAL_DIR", tmp_path / "journal")
    monkeypatch.setattr(volume_manager, "COMPUTE_HOST", "comp01")
    state = {"copies": [], "connects": [], "disconnects": [], "copy_error": None}

    def fake_connect(volume, rpc):
        state["connects"].append(volume)
        if volume["path"].startswith("rbd:"):
            return volume["path"]
        return Path(NEW_DEVICE) if volume.get("host") not in (None, "comp01") else Path(volume["path"])

    def fake_copy(domain, target, dest, **kw):
        state["copies"].append((domain, target, str(dest), kw))
        if state["copy_error"]:
            raise state["copy_error"]

    monkeypatch.setattr(volume_manager, "connect", fake_connect)
    def fake_disconnect(vid, host, rpc, session=None):
        state["disconnects"].append((vid, host))
        state["logouts"].append(session)

    monkeypatch.setattr(volume_manager, "disconnect", fake_disconnect)
    monkeypatch.setattr(libvirt_driver, "block_copy", fake_copy)
    state["source"] = OLD_DEVICE   # what the domain's disk points at before the copy
    state["logouts"] = []
    monkeypatch.setattr(libvirt_driver, "disk_source", lambda domain, target: state["source"])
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


def _join(worker_main):
    for _server, thread in list(worker_main._volume_copies.values()):
        thread.join(5)


def test_the_cast_handler_tells_block_store_when_the_migration_cannot_even_start(monkeypatch, env):
    from services.compute_worker.app import main as worker_main

    rpc = FakeRpc()
    rpc.close = lambda: None
    monkeypatch.setattr(worker_main, "RPCClient", lambda *a, **k: rpc)
    bad = payload(new={"backend": "lvm", "path": "/dev/vg/vol-1", "host": "stor02"})
    del bad["libvirt_domain_name"]

    worker_main.handle_migrate_attached_volume(bad)   # must not raise: the volume would stay `migrating` for ever
    _join(worker_main)

    [(queue, method, body)] = rpc.casts
    assert (queue, method) == ("block-store.stor02", "abort_online_migration") and "libvirt domain" in body["error"]
    assert worker_main.HANDLERS["migrate_attached_volume"] is worker_main.handle_migrate_attached_volume


def test_the_cast_handler_runs_a_normal_migration(monkeypatch, env):
    from services.compute_worker.app import main as worker_main

    env["rpc"].close = lambda: None
    monkeypatch.setattr(worker_main, "RPCClient", lambda *a, **k: env["rpc"])

    worker_main.handle_migrate_attached_volume(payload())
    _join(worker_main)

    assert env["rpc"].casts[0][1] == "finish_online_migration"


# ── two storage nodes export the same target name ────────────────────────────

def lvm_to_lvm():
    return payload(new={"backend": "lvm", "path": "/dev/vg/vol-1", "host": "stor02"})


def test_after_the_copy_the_session_the_disk_was_on_is_closed_not_the_first_one_of_that_name(env, monkeypatch):
    monkeypatch.setattr(volume_manager, "connect", lambda volume, rpc: Path(NEW_DEVICE))

    volume_manager.migrate_attached_volume(lvm_to_lvm(), env["rpc"])

    assert env["disconnects"] == [(VOLUME_ID, "stor01")] and env["logouts"] == [(OLD_PORTAL, IQN)]


def test_after_a_failed_copy_only_the_session_to_the_new_volume_is_closed(env, monkeypatch):
    monkeypatch.setattr(volume_manager, "connect", lambda volume, rpc: Path(NEW_DEVICE))
    env["copy_error"] = libvirt_driver.MigrationError("did not catch up")

    volume_manager.migrate_attached_volume(lvm_to_lvm(), env["rpc"])

    assert env["disconnects"] == [(VOLUME_ID, "stor02")] and env["logouts"] == [(NEW_PORTAL, IQN)]


def test_when_the_old_session_cannot_be_told_apart_nothing_is_logged_out(env, monkeypatch):
    monkeypatch.setattr(volume_manager, "connect", lambda volume, rpc: Path(NEW_DEVICE))
    env["source"] = None

    volume_manager.migrate_attached_volume(lvm_to_lvm(), env["rpc"])

    assert env["disconnects"] == []   # picking one by name could cut the disk the guest now uses
    assert env["rpc"].casts[0][1] == "finish_online_migration"
