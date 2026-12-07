"""Online migration of an attached volume, the block-store worker's three steps: make the volume on the other backend and hand
the copy to the compute worker; when the copy is done keep the record right and delete the old volume; when it failed
delete the new volume and put the record back."""
import pytest

from services.block_store_worker.app import main as worker
from services.block_store_worker.app.drivers import ceph, lvm

VOLUME_ID = "11111111-2222-3333-4444-555555555555"
NAME = "vol-111111112222333344445555"


class FakeRpc:
    def __init__(self):
        self.casts = []

    def cast(self, queue, method, payload):
        self.casts.append((queue, method, payload))


@pytest.fixture
def env(monkeypatch):
    seen = {"calls": [], "updates": [], "rpc": FakeRpc()}
    monkeypatch.setattr(worker, "_rpc", seen["rpc"])
    monkeypatch.setattr(worker, "BLOCK_STORE_HOST", "stor01")
    monkeypatch.setattr(worker, "ISCSI_EXPORT", False)
    monkeypatch.setattr(worker, "conductor_update_volume", lambda vid, fields: seen["updates"].append((vid, fields)))
    monkeypatch.setattr(lvm, "create", lambda name, size, **kw: seen["calls"].append(("lvm.create", name, size)) or f"/dev/vg/{name}")
    monkeypatch.setattr(lvm, "delete", lambda name: seen["calls"].append(("lvm.delete", name)))
    monkeypatch.setattr(lvm, "exists", lambda name: False)
    for driver in (lvm, ceph):
        monkeypatch.setattr(driver, "has_snapshots", lambda name: False)
    monkeypatch.setattr(ceph, "create", lambda name, size: seen["calls"].append(("ceph.create", name, size)) or f"rbd:volumes/{name}")
    monkeypatch.setattr(ceph, "delete", lambda name: seen["calls"].append(("ceph.delete", name)))
    monkeypatch.setattr(ceph, "set_qos", lambda image, max_iops=None, max_throughput_mbps=None: seen["calls"].append(("ceph.set_qos", image, max_iops, max_throughput_mbps)))
    return seen


def start_args(**kw):
    return {"volume_id": VOLUME_ID, "backend": "lvm", "path": f"/dev/vg/{NAME}", "host": "stor01", "source_host": "stor01", "size_gb": 3,
            "target_backend": "ceph", "id": "srv-1", "libvirt_domain_name": "dom-1", "compute_host": "comp01", "target_dev": "sdc", **kw}


# ── make the new volume and hand over ─────────────────────────────────────────

def test_a_ceph_volume_is_made_under_the_standard_name_and_the_copy_goes_to_the_compute_node(env):
    worker.handle_migrate_volume_online(start_args())

    assert ("ceph.create", NAME, 3) in env["calls"]
    [(queue, method, body)] = env["rpc"].casts
    assert (queue, method) == ("compute.comp01", "migrate_attached_volume")
    assert body["new_volume"] == {"volume_id": VOLUME_ID, "path": f"rbd:volumes/{NAME}", "backend": "ceph", "host": None}
    assert body["volume"]["path"] == f"/dev/vg/{NAME}" and body["volume"]["host"] == "stor01" and body["volume"]["target_dev"] == "sdc"
    assert body["libvirt_domain_name"] == "dom-1" and body["id"] == "srv-1"
    assert env["updates"] == []   # the record is not touched until the copy is done


def test_the_limits_of_the_volume_type_are_put_on_the_new_ceph_image(env):
    worker.handle_migrate_volume_online(start_args(max_iops=500, max_throughput=20))

    assert ("ceph.set_qos", NAME, 500, 20) in env["calls"]


def test_an_lvm_volume_is_made_on_this_node_and_this_node_is_its_host(env):
    worker.handle_migrate_volume_online(start_args(backend="ceph", path=f"rbd:volumes/{NAME}", host="stor01", source_host=None, target_backend="lvm"))

    assert ("lvm.create", NAME, 3) in env["calls"]
    body = env["rpc"].casts[0][2]
    assert body["new_volume"] == {"volume_id": VOLUME_ID, "path": f"/dev/vg/{NAME}", "backend": "lvm", "host": "stor01"}
    assert body["volume"]["host"] is None   # the old Ceph image has no home node: "host" in the message only routed it here


def test_the_same_backend_is_refused_and_the_record_goes_back_to_in_use(env):
    worker.handle_migrate_volume_online(start_args(target_backend="lvm"))

    assert env["rpc"].casts == [] and env["calls"] == []
    assert env["updates"][0][1]["status"] == "in-use" and "different backend" in env["updates"][0][1]["error_message"]


def test_when_the_new_volume_cannot_be_made_the_record_goes_back_to_in_use_and_nothing_is_cast(env, monkeypatch):
    monkeypatch.setattr(ceph, "create", lambda name, size: (_ for _ in ()).throw(RuntimeError("pool full")))

    worker.handle_migrate_volume_online(start_args())

    assert env["rpc"].casts == []
    assert env["updates"] == [(VOLUME_ID, {"status": "in-use", "error_message": "online migration failed: pool full"})]


# ── LVM to the LVM of another node ───────────────────────────────────────────

def node_args(**kw):
    return start_args(**{"target_backend": "lvm", "host": "stor01", "node": "stor01", "source_host": "stor02", "root": True, **kw})


def test_the_named_node_makes_the_lv_and_passes_on_that_it_is_a_root_disk(env):
    worker.handle_migrate_volume_online(node_args())

    assert env["calls"] == [("lvm.create", NAME, 3)]
    [(queue, method, body)] = env["rpc"].casts
    assert (queue, method) == ("compute.comp01", "migrate_attached_volume")
    assert body["volume"]["host"] == "stor02" and body["new_volume"]["host"] == "stor01" and body["new_volume"]["backend"] == "lvm"
    assert body["root"] is True


@pytest.mark.parametrize("change", [{"node": None}, {"node": "stor03"}, {"source_host": "stor01"}, {"source_host": None}])
def test_lvm_to_lvm_is_refused_unless_this_is_the_named_node_and_another_node_holds_the_volume(env, change):
    worker.handle_migrate_volume_online(node_args(**change))   # stor01 holding the volume itself would remove its own LV

    assert env["calls"] == [] and env["rpc"].casts == []
    assert env["updates"][0][1]["status"] == "in-use"


def test_an_lv_of_that_name_already_on_the_node_is_not_removed(env, monkeypatch):
    monkeypatch.setattr(lvm, "exists", lambda name: True)

    worker.handle_migrate_volume_online(node_args())

    assert env["calls"] == [] and env["rpc"].casts == []
    assert env["updates"][0][1]["status"] == "in-use" and NAME in env["updates"][0][1]["error_message"]


# ── finished ──────────────────────────────────────────────────────────────────

def finish_args(**kw):
    return {"volume_id": VOLUME_ID, "old": {"backend": "lvm", "path": f"/dev/vg/{NAME}", "host": "stor01"},
            "new": {"path": f"rbd:volumes/{NAME}", "backend": "ceph", "host": None}, **kw}


def test_when_the_copy_is_done_the_record_points_at_the_new_volume_and_the_old_one_is_deleted(env):
    worker.handle_finish_online_migration(finish_args())

    assert env["updates"] == [(VOLUME_ID, {"status": "in-use", "path": f"rbd:volumes/{NAME}", "backend": "ceph", "host": None, "error_message": None})]
    assert env["calls"] == [("lvm.delete", NAME)]


def test_the_record_is_updated_before_the_old_volume_is_deleted_and_a_failed_delete_does_not_undo_it(env, monkeypatch):
    order = []
    monkeypatch.setattr(worker, "conductor_update_volume", lambda vid, fields: order.append("record"))
    monkeypatch.setattr(lvm, "delete", lambda name: (order.append("delete"), (_ for _ in ()).throw(RuntimeError("busy")))[1])

    worker.handle_finish_online_migration(finish_args())   # must not raise

    assert order == ["record", "delete"]


def test_an_old_ceph_image_is_deleted_with_rbd(env):
    worker.handle_finish_online_migration(finish_args(old={"backend": "ceph", "path": f"rbd:volumes/{NAME}", "host": None},
                                                      new={"path": f"/dev/vg/{NAME}", "backend": "lvm", "host": "stor02"}))

    assert env["calls"] == [("ceph.delete", NAME)]
    assert env["updates"][0][1]["host"] == "stor02"


def test_after_a_failure_past_the_pivot_both_volumes_stay_and_the_warning_is_on_the_record(env):
    worker.handle_finish_online_migration(finish_args(keep_source=True, warning="saved definition not updated"))

    assert env["calls"] == []
    assert env["updates"][0][1]["path"] == f"rbd:volumes/{NAME}" and env["updates"][0][1]["error_message"] == "saved definition not updated"


def test_an_exported_old_lv_is_unexported_before_it_is_deleted(env, monkeypatch):
    monkeypatch.setattr(worker, "ISCSI_EXPORT", True)
    monkeypatch.setattr(worker.iscsi, "remove", lambda lv: env["calls"].append(("iscsi.remove", lv)))

    worker.handle_finish_online_migration(finish_args())

    assert env["calls"] == [("iscsi.remove", NAME), ("lvm.delete", NAME)]


# ── failed ────────────────────────────────────────────────────────────────────

def test_a_failed_copy_deletes_the_new_volume_and_puts_the_record_back(env):
    worker.handle_abort_online_migration({"volume_id": VOLUME_ID, "old": {"backend": "lvm", "path": f"/dev/vg/{NAME}", "host": "stor01"},
                                          "new": {"path": f"rbd:volumes/{NAME}", "backend": "ceph", "host": None}, "error": "did not catch up"})

    assert env["calls"] == [("ceph.delete", NAME)]
    assert env["updates"] == [(VOLUME_ID, {"status": "in-use", "error_message": "online migration failed: did not catch up"})]


def test_a_cancelled_copy_deletes_the_new_volume_and_says_it_was_cancelled(env):
    worker.handle_abort_online_migration({"volume_id": VOLUME_ID, "old": {"backend": "lvm"},
                                          "new": {"path": f"rbd:volumes/{NAME}", "backend": "ceph", "host": None},
                                          "error": "the copy of sda was cancelled", "cancelled": True})

    assert env["calls"] == [("ceph.delete", NAME)]
    assert env["updates"] == [(VOLUME_ID, {"status": "in-use", "error_message": "online migration cancelled on request"})]


def test_a_new_lvm_volume_is_deleted_with_lvremove_after_its_export_is_removed(env, monkeypatch):
    monkeypatch.setattr(worker, "ISCSI_EXPORT", True)
    monkeypatch.setattr(worker.iscsi, "remove", lambda lv: env["calls"].append(("iscsi.remove", lv)))

    worker.handle_abort_online_migration({"volume_id": VOLUME_ID, "old": {"backend": "ceph"}, "new": {"backend": "lvm", "path": f"/dev/vg/{NAME}", "host": "stor01"}, "error": "x"})

    assert env["calls"] == [("iscsi.remove", NAME), ("lvm.delete", NAME)]


def test_the_handlers_are_registered():
    for name in ("migrate_volume_online", "finish_online_migration", "abort_online_migration"):
        assert worker.HANDLERS[name] is getattr(worker, f"handle_{name}")


# ── NFS ───────────────────────────────────────────────────────────────────────

@pytest.fixture
def nfs_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(worker.nfs, "STORAGE_NFS_DIR", str(tmp_path))
    monkeypatch.setattr(worker.nfs, "run", lambda cmd, **kw: open(cmd[4], "w").close())   # qemu-img create -f qcow2 PATH SIZE
    return tmp_path


def test_an_nfs_volume_is_made_as_a_qcow2_file_with_no_home_node(env, nfs_dir):
    worker.handle_migrate_volume_online(start_args(target_backend="nfs"))

    file = nfs_dir / f"{NAME}.qcow2"
    assert file.exists()
    assert env["rpc"].casts[0][2]["new_volume"] == {"volume_id": VOLUME_ID, "path": str(file), "backend": "nfs", "host": None}


def test_a_file_that_is_already_there_is_not_overwritten(env, nfs_dir):
    file = nfs_dir / f"{NAME}.qcow2"
    file.write_text("kept")

    worker.handle_migrate_volume_online(start_args(target_backend="nfs"))

    assert file.read_text() == "kept" and env["rpc"].casts == []
    assert env["updates"][0][1]["status"] == "in-use" and "already" in env["updates"][0][1]["error_message"]


def test_an_aborted_move_to_nfs_deletes_the_new_file(env, nfs_dir):
    file = nfs_dir / f"{NAME}.qcow2"
    file.write_text("half")

    worker.handle_abort_online_migration({"volume_id": VOLUME_ID, "old": {"backend": "lvm"},
                                          "new": {"path": str(file), "backend": "nfs", "host": None}, "error": "x"})

    assert not file.exists() and env["calls"] == []


def test_a_finished_move_from_nfs_deletes_the_old_file(env, nfs_dir):
    file = nfs_dir / f"{NAME}.qcow2"
    file.write_text("old")

    worker.handle_finish_online_migration({"volume_id": VOLUME_ID, "old": {"backend": "nfs", "path": str(file)},
                                           "new": {"path": f"rbd:volumes/{NAME}", "backend": "ceph", "host": None}})

    assert not file.exists() and env["updates"][0][1]["backend"] == "ceph"


def test_an_nfs_source_goes_to_lvm(env):
    worker.handle_migrate_volume_online(start_args(backend="nfs", path=f"/v/{NAME}.qcow2", source_host=None, target_backend="lvm"))

    assert ("lvm.create", NAME, 3) in env["calls"] and env["rpc"].casts[0][2]["volume"]["backend"] == "nfs"


# ── encrypted ─────────────────────────────────────────────────────────────────

GIB = 1024 ** 3


@pytest.fixture
def sealed(env, monkeypatch):
    env["size"], env["rpc"].calls = 3 * GIB - 2 ** 21, []

    def call(queue, method, args, timeout=None):
        env["rpc"].calls.append((queue, method, args))
        if isinstance(env["size"], Exception):
            raise env["size"]
        return {"bytes": env["size"]}

    env["rpc"].call = call
    monkeypatch.setattr(worker.luks, "create_exact", lambda backend, lv, size_gb, size, key: env["calls"].append(
        ("luks", backend, lv, size_gb, size, key)) or f"made:{backend}")
    return env


@pytest.mark.parametrize("target,source,host", [("ceph", "lvm", None), ("nfs", "lvm", None), ("lvm", "ceph", "stor01")])
def test_an_encrypted_volume_is_made_in_the_size_the_guest_sees(sealed, monkeypatch, target, source, host):
    monkeypatch.setattr(worker.nfs, "exists", lambda lv: False)

    worker.handle_migrate_volume_online(start_args(backend=source, target_backend=target, encryption_key_id="sec-1"))

    assert sealed["rpc"].calls == [("compute.comp01", "guest_disk_size", {"libvirt_domain_name": "dom-1", "target_dev": "sdc", "volume_id": VOLUME_ID})]
    assert sealed["calls"] == [("luks", target, NAME, 3, 3 * GIB - 2 ** 21, "sec-1")]   # and no plain volume
    body = sealed["rpc"].casts[0][2]
    assert body["volume"]["encryption_key_id"] == "sec-1"
    assert body["new_volume"] == {"volume_id": VOLUME_ID, "path": f"made:{target}", "backend": target, "host": host}


@pytest.mark.parametrize("size", [RuntimeError("timeout"), 0, None])
def test_an_encrypted_volume_stays_when_the_compute_worker_does_not_know_the_size(sealed, size):
    sealed["size"] = size

    worker.handle_migrate_volume_online(start_args(encryption_key_id="sec-1"))

    assert sealed["calls"] == [] and sealed["rpc"].casts == []
    assert sealed["updates"][0][1]["status"] == "in-use"


def test_a_plain_volume_does_not_ask_for_the_size(sealed):
    worker.handle_migrate_volume_online(start_args())

    assert sealed["rpc"].calls == [] and "encryption_key_id" not in sealed["rpc"].casts[0][2]["volume"]
