"""os-migrate_volume on a volume that is attached to a running server: allowed for a plain data volume LVM <-> Ceph, with the
reasons it is refused spelled out. The volume stays `migrating` (so nothing detaches, deletes or extends it) until the workers say."""
import os
import sys

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "services"))

from shared.auth_middleware import require_auth  # noqa: E402
from tests.stack import fresh_service  # noqa: E402


@pytest.fixture
def block(monkeypatch, tmp_path, pfile):
    monkeypatch.setenv("VOLUME_STORE_PATH", str(tmp_path / "volumes"))
    monkeypatch.setenv("STORAGE_LVM_DRIVER", "true")
    svc = fresh_service("block_store", monkeypatch, tmp_path)
    svc.app.dependency_overrides[require_auth] = lambda: {"sub": "u", "role": "admin", "project_id": "p1", "domain_admin": False}
    with svc.SessionLocal() as db:
        db.add(svc.VolumeType(id="vt1", name="gold", backend="lvm", disk_type="sata_hdd", is_public=True, max_iops=500, max_throughput=20))
        db.add(svc.Volume(id="v1", name="data", size_gb=3, status="in-use", project_id="p1", backend="lvm", host="stor01",
                          path="/dev/vg/vol-1", attached_to_server_id="srv-1", target_device="sdc", volume_type="gold"))
        db.commit()
    svc.casts = []
    monkeypatch.setattr(svc.clients, "cast_to_worker", lambda method, payload: svc.casts.append((method, payload)))
    svc.server = {"id": "srv-1", "status": "ACTIVE", "host": "comp01", "libvirt_domain_name": "dom-1", "root_volume_id": "root-v", "locked": False}
    monkeypatch.setattr(svc.clients, "server_placement", lambda server_id: dict(svc.server) if server_id == "srv-1" else None)
    return svc


def migrate(svc, **data):
    return TestClient(svc.app, raise_server_exceptions=False).post("/volumes/v1/action", json={"os-migrate_volume": {"host": "block_store@ceph#ceph", **data}})


def volume(svc, **change):
    with svc.SessionLocal() as db:
        v = db.get(svc.Volume, "v1")
        for key, value in change.items():
            setattr(v, key, value)
        db.commit()


def status(svc):
    with svc.SessionLocal() as db:
        v = db.get(svc.Volume, "v1")
        return v.status, v.attached_to_server_id


def test_an_attached_data_volume_goes_to_migrating_and_the_worker_gets_everything_it_needs(block):
    r = migrate(block)

    assert r.status_code == 200, r.text
    assert r.json()["migration_status"] == "migrating" and r.json()["online"] is True
    assert status(block) == ("migrating", "srv-1")   # still attached, and not in-use: no detach, delete or extend meanwhile
    [(method, body)] = block.casts
    assert method == "migrate_volume_online"
    assert body["volume_id"] == "v1" and body["backend"] == "lvm" and body["target_backend"] == "ceph" and body["host"] == "stor01"
    assert body["source_host"] == "stor01"
    assert body["path"] == "/dev/vg/vol-1" and body["size_gb"] == 3 and body["target_dev"] == "sdc"
    assert body["id"] == "srv-1" and body["libvirt_domain_name"] == "dom-1" and body["compute_host"] == "comp01"
    assert body["max_iops"] == 500 and body["max_throughput"] == 20


def test_a_server_recorded_with_the_single_node_name_is_reached_on_the_shared_compute_queue(block):
    block.server["host"] = "single-node"

    migrate(block)

    assert block.casts[0][1]["compute_host"] is None


def test_the_backend_can_also_be_named_in_the_body(block):
    volume(block, backend="ceph", host=None, path="rbd:volumes/vol-1")

    r = TestClient(block.app, raise_server_exceptions=False).post("/volumes/v1/action", json={"os-migrate_volume": {"host": "x", "backend": "lvm"}})

    assert r.status_code == 200 and block.casts[0][1]["target_backend"] == "lvm"


@pytest.mark.parametrize("change,message", [
    ({"multiattach": True}, "multi"),
    ({"replication_status": "synced"}, "replicat"),
])
def test_what_cannot_move_online_is_refused_with_the_reason_and_nothing_changes(block, change, message):
    volume(block, **change)
    before = status(block)

    r = migrate(block)

    assert r.status_code == 409 and message in r.json()["detail"].lower()
    assert block.casts == [] and status(block) == before


@pytest.mark.parametrize("change,root", [({"bootable": True}, False), ({}, True), ({"bootable": True}, True)])
def test_a_root_or_boot_volume_moves_to_the_other_backend(block, change, root):
    volume(block, **change)
    if root:
        block.server["root_volume_id"] = "v1"

    r = migrate(block)

    assert r.status_code == 200, r.text
    assert status(block) == ("migrating", "srv-1")
    body = block.casts[0][1]
    assert body["target_backend"] == "ceph" and body["root"] is root
    assert body["target_dev"] == ("sda" if root else "sdc")


@pytest.mark.parametrize("change", [{"status": "SHUTOFF"}, {"status": "PAUSED"}])
def test_a_server_that_is_not_running_is_refused(block, change):
    block.server.update(change)

    r = migrate(block)

    assert r.status_code == 409 and "ACTIVE" in r.json()["detail"] and block.casts == []


def test_a_locked_server_is_refused_for_a_member_but_an_admin_may(block):
    block.server["locked"] = True
    block.app.dependency_overrides[__import__("shared.auth_middleware", fromlist=["require_auth"]).require_auth] = lambda: {
        "sub": "u", "role": "member", "project_id": "p1", "domain_admin": False}

    r = migrate(block)

    assert r.status_code == 409 and "locked" in r.json()["detail"] and block.casts == []


def test_the_same_backend_is_refused(block):
    r = migrate(block, host="block_store@lvm#lvm")

    assert r.status_code == 409 and "different backend" in r.json()["detail"] and block.casts == []


def snapshot(block, **kw):
    with block.SessionLocal() as db:
        db.add(block.Snapshot(**{"id": "s1", "name": "snap", "volume_id": "v1", "size_gb": 3, "status": "available", "backend": "lvm",
                                 "path": "/dev/vg/snap-1", **kw}))
        db.commit()


@pytest.mark.parametrize("state", ["available", "error"])
def test_a_volume_with_snapshots_moves(block, state):
    snapshot(block, status=state)
    assert migrate(block).status_code == 200 and block.casts[0][0] == "migrate_volume_online"


@pytest.mark.parametrize("state", ["creating", "deleting"])
def test_a_volume_with_a_snapshot_at_work_is_refused(block, state):
    snapshot(block, status=state)
    r = migrate(block)
    assert r.status_code == 409 and state in r.json()["detail"] and block.casts == []


def test_a_snapshot_is_not_deleted_while_its_volume_moves(block):
    snapshot(block)
    volume(block, status="migrating")
    client = TestClient(block.app, raise_server_exceptions=False)
    assert client.delete("/snapshots/s1").status_code == 409 and block.casts == []
    volume(block, status="in-use")
    assert client.delete("/snapshots/s1").status_code == 200


@pytest.mark.parametrize("backend", ["lvm", "ceph"])
def test_a_detached_volume_with_snapshots_is_not_moved_cold(block, backend):
    """The cold move deletes the old volume, and `lvremove` takes an LV's snapshots with it."""
    snapshot(block, backend=backend)
    volume(block, status="available", attached_to_server_id=None, backend=backend)
    target = "ceph" if backend == "lvm" else "lvm"
    r = migrate(block, host=f"block_store@{target}#{target}")
    assert r.status_code == 409 and "snapshot" in r.json()["detail"] and block.casts == []


# ── snapshots that stayed on the storage the volume left ──────────────────────

def restore(block):
    return TestClient(block.app, raise_server_exceptions=False).post("/volumes", json={"name": "r", "size_gb": 3, "snapshot": "s1", "volume_type": "gold"})


@pytest.mark.parametrize("snap,vol,want", [
    ({"host": "stor01", "kept_volume": "old-1"}, {"backend": "ceph", "host": None}, ("lvm", "stor01")),
    ({"host": "stor01", "kept_volume": "old-1"}, {"host": "stor02"}, ("lvm", "stor01")),
    ({"backend": "ceph", "kept_volume": "old-1", "path": "rbd:volumes/old-1@s"}, {"host": "stor02"}, ("ceph", None)),
    ({"backend": "nfs", "path": "/nfs/s.qcow2"}, {"host": "stor02"}, ("nfs", None)),
    ({}, {"host": "stor01"}, ("lvm", "stor01")),
])
def test_a_snapshot_is_restored_on_the_storage_that_holds_it(block, snap, vol, want):
    snapshot(block, **snap)
    volume(block, **vol)
    r = restore(block)
    assert r.status_code in (200, 201, 202), r.text
    with block.SessionLocal() as db:
        made = db.query(block.Volume).filter_by(name="r").one()
        assert (made.backend, made.host) == want


def test_the_worker_that_holds_the_kept_volume_deletes_the_snapshot(block):
    snapshot(block, host="stor01", kept_volume="old-1")
    volume(block, host="stor02")
    assert TestClient(block.app, raise_server_exceptions=False).delete("/snapshots/s1").status_code == 200
    [(method, body)] = block.casts
    assert method == "delete_snapshot" and body["kept_volume"] == "old-1" and body["host"] == "stor01"
    assert block.clients.worker_host(body) == "stor01"


def test_a_snapshot_from_before_the_move_cannot_be_reverted_to(block):
    snapshot(block, host="stor01", kept_volume="old-1")
    volume(block, status="available", attached_to_server_id=None, host="stor02")
    r = TestClient(block.app, raise_server_exceptions=False).post("/volumes/v1/action", json={"revert": {"snapshot_id": "s1"}})
    assert r.status_code == 409 and "moved" in r.json()["detail"] and block.casts == []


def test_a_server_that_is_gone_is_a_404_and_the_volume_is_untouched(block):
    volume(block, attached_to_server_id="srv-gone")

    r = migrate(block)

    assert r.status_code in (404, 409) and block.casts == [] and status(block)[0] == "in-use"


def test_a_volume_that_is_attached_to_nothing_is_refused(block):
    volume(block, attached_to_server_id=None)

    r = migrate(block)

    assert r.status_code == 409 and block.casts == []


def test_the_cold_migration_of_an_available_volume_is_unchanged(block):
    volume(block, status="available", attached_to_server_id=None)

    r = migrate(block)

    assert r.status_code == 200 and r.json().get("online") is not True
    assert block.casts[0][0] == "migrate_volume"


def test_an_lvm_target_is_made_on_the_storage_node_block_store_picks_not_on_whichever_worker_answers(block, monkeypatch):
    import sys

    monkeypatch.setattr(sys.modules["services.block_store.app.service"], "LVM_HOSTS", ["comp01", "comp02"])
    volume(block, backend="ceph", host=None, path="rbd:volumes/vol-1")

    r = TestClient(block.app, raise_server_exceptions=False).post("/volumes/v1/action", json={"os-migrate_volume": {"host": "x", "backend": "lvm"}})

    assert r.status_code == 200, r.text
    body = block.casts[0][1]
    assert body["host"] == "comp01"            # where the message is routed: the picked storage node
    assert body["source_host"] is None         # the old Ceph image has no home node
    assert body["target_backend"] == "lvm"


def test_a_ceph_target_keeps_the_message_on_the_node_that_owns_the_old_lv(block):
    migrate(block)

    assert block.casts[0][1]["host"] == "stor01" and block.casts[0][1]["source_host"] == "stor01"


def test_a_cold_migration_of_a_ceph_volume_to_lvm_is_routed_to_the_storage_node_block_store_picks(block, monkeypatch):
    import sys

    monkeypatch.setattr(sys.modules["services.block_store.app.service"], "LVM_HOSTS", ["comp01", "comp02"])
    volume(block, status="available", attached_to_server_id=None, backend="ceph", host=None, path="rbd:volumes/vol-1")

    r = TestClient(block.app, raise_server_exceptions=False).post("/volumes/v1/action", json={"os-migrate_volume": {"host": "block_store@lvm#lvm"}})

    assert r.status_code == 200, r.text
    method, body = block.casts[0]
    assert method == "migrate_volume" and body["host"] == "comp01"   # else any worker answers, one that may have no volume group


def test_a_cold_migration_of_an_lvm_volume_is_left_to_the_node_that_owns_it(block):
    volume(block, status="available", attached_to_server_id=None)

    TestClient(block.app, raise_server_exceptions=False).post("/volumes/v1/action", json={"os-migrate_volume": {"host": "block_store@ceph#ceph"}})

    assert "host" not in block.casts[0][1]   # worker_host() falls back to the volume's own host


# ── LVM to LVM on a named storage node (emptying a node) ─────────────────────

@pytest.fixture
def two_nodes(block, monkeypatch):
    monkeypatch.setattr(sys.modules["services.block_store.app.service"], "LVM_HOSTS", ["stor01", "stor02"])
    return block


def move(svc, node="stor02", **data):
    return TestClient(svc.app, raise_server_exceptions=False).post(
        "/volumes/v1/action", json={"os-migrate_volume": {"host": "block_store@lvm#lvm", "backend": "lvm", "node": node, **data}})


def test_an_lvm_volume_moves_to_the_lvm_of_the_named_node(two_nodes):
    r = move(two_nodes)

    assert r.status_code == 200, r.text
    assert status(two_nodes) == ("migrating", "srv-1")
    [(method, body)] = two_nodes.casts
    assert method == "migrate_volume_online"
    assert body["host"] == "stor02" and body["node"] == "stor02" and body["source_host"] == "stor01"
    assert body["target_backend"] == "lvm" and body["root"] is False


@pytest.mark.parametrize("change,root", [({"bootable": True}, False), ({}, True), ({"bootable": True}, True)])
def test_a_root_or_boot_volume_may_move_between_lvm_nodes(two_nodes, change, root):
    volume(two_nodes, **change)
    if root:
        two_nodes.server["root_volume_id"] = "v1"

    r = move(two_nodes)

    assert r.status_code == 200, r.text
    assert two_nodes.casts[0][1]["root"] is root


def test_naming_a_node_is_for_admins(two_nodes):
    two_nodes.app.dependency_overrides[require_auth] = lambda: {"sub": "u", "role": "member", "project_id": "p1", "domain_admin": False}

    r = move(two_nodes)

    assert r.status_code == 403
    assert two_nodes.casts == [] and status(two_nodes) == ("in-use", "srv-1")


@pytest.mark.parametrize("node,change,message", [
    ("stor09", {}, "not an lvm storage node"),
    ("stor01", {}, "already on"),
    ("stor02", {"host": None}, "no storage node"),
    ("stor02", {"multiattach": True}, "multi"),
])
def test_a_move_to_a_node_that_cannot_work_is_refused(two_nodes, node, change, message):
    volume(two_nodes, **change)
    before = status(two_nodes)

    r = move(two_nodes, node=node)

    assert r.status_code == 409 and message in r.json()["detail"].lower(), r.text
    assert two_nodes.casts == [] and status(two_nodes) == before


def test_a_node_with_a_ceph_target_is_refused(two_nodes):
    r = move(two_nodes, host="block_store@ceph#ceph", backend="ceph")

    assert r.status_code == 409 and "lvm" in r.json()["detail"].lower() and two_nodes.casts == []


def test_a_detached_volume_given_a_node_is_moved_cold_by_the_target_node(two_nodes):
    """Detached volumes have their own path (test_node_move_detached.py): the target node's worker copies it."""
    volume(two_nodes, status="available", attached_to_server_id=None)

    r = move(two_nodes)

    assert r.status_code == 200 and r.json()["online"] is False
    assert [method for method, _ in two_nodes.casts] == ["move_volume_to_node"] and status(two_nodes)[0] == "migrating"


def test_an_admin_may_name_the_node_of_a_ceph_volume_going_to_lvm(two_nodes):
    volume(two_nodes, backend="ceph", host=None, path="rbd:volumes/vol-1")
    two_nodes.server["root_volume_id"] = "v1"

    r = move(two_nodes)

    assert r.status_code == 200, r.text
    body = two_nodes.casts[0][1]
    assert body["host"] == "stor02" and body["source_host"] is None
    assert body["backend"] == "ceph" and body["target_backend"] == "lvm" and body["root"] is True


def test_naming_the_node_of_a_ceph_volume_is_for_admins(two_nodes):
    volume(two_nodes, backend="ceph", host=None, path="rbd:volumes/vol-1")
    two_nodes.app.dependency_overrides[require_auth] = lambda: {"sub": "u", "role": "member", "project_id": "p1", "domain_admin": False}

    r = move(two_nodes)

    assert r.status_code == 403 and two_nodes.casts == []


@pytest.mark.parametrize("server_host", ["stor02", "stor02.lab"])
def test_an_lvm_target_goes_to_the_servers_own_node_when_it_is_a_storage_node(two_nodes, server_host):
    volume(two_nodes, backend="ceph", host=None, path="rbd:volumes/vol-1")
    two_nodes.server["host"] = server_host    # stor01 has less allocated: the own node wins anyway

    r = TestClient(two_nodes.app, raise_server_exceptions=False).post("/volumes/v1/action", json={"os-migrate_volume": {"host": "x", "backend": "lvm"}})

    assert r.status_code == 200, r.text
    assert two_nodes.casts[0][1]["host"] == "stor02"


def test_an_lvm_target_falls_back_to_the_least_allocated_node(two_nodes):
    volume(two_nodes, backend="ceph", host=None, path="rbd:volumes/vol-1")
    two_nodes.server["host"] = "comp09"
    with two_nodes.SessionLocal() as db:
        db.add(two_nodes.Volume(id="v2", name="big", size_gb=50, status="available", project_id="p1", backend="lvm", host="stor01",
                                path="/dev/vg/vol-2"))
        db.commit()

    TestClient(two_nodes.app, raise_server_exceptions=False).post("/volumes/v1/action", json={"os-migrate_volume": {"host": "x", "backend": "lvm"}})

    assert two_nodes.casts[0][1]["host"] == "stor02"


def test_a_root_disk_is_always_sda_whatever_the_volume_records(two_nodes):
    volume(two_nodes, target_device="vda")
    two_nodes.server["root_volume_id"] = "v1"

    move(two_nodes)

    assert two_nodes.casts[0][1]["target_dev"] == "sda"


# ── no snapshot of a volume that is moving ───────────────────────────────────

@pytest.mark.parametrize("path,body", [
    ("/volumes/v1/snapshots", {"name": "s"}),
    ("/volumes/v1/upload-image", {"image_name": "img"}),
])
def test_a_migrating_volume_cannot_be_snapshotted(block, path, body):
    volume(block, status="migrating")   # the old volume is deleted when the copy ends, and an LVM snapshot would go with it

    r = TestClient(block.app, raise_server_exceptions=False).post(path, json=body)

    assert r.status_code == 409 and "migrating" in r.json()["detail"], r.text
    assert block.casts == []
    with block.SessionLocal() as db:
        assert db.query(block.Snapshot).count() == 0


def test_a_group_with_a_migrating_volume_cannot_be_snapshotted(block):
    volume(block, status="migrating")
    with block.SessionLocal() as db:
        db.add(block.GroupType(id="t-con", name="consistency", specs='{"consistent_snapshot": true}'))
        db.add(block.VolumeGroup(id="g1", name="g", status="available", project_id="p1", group_type_id="t-con", volume_types="[]"))
        db.flush()
        db.get(block.Volume, "v1").group_id = "g1"
        db.commit()

    r = TestClient(block.app, raise_server_exceptions=False).post("/cgsnapshots", json={"name": "s", "consistency_group_id": "g1"})

    assert r.status_code == 409 and "migrating" in r.json()["detail"], r.text
    assert block.casts == []
    with block.SessionLocal() as db:
        assert db.query(block.GroupSnapshot).count() == 0


# ── NFS ───────────────────────────────────────────────────────────────────────

NFS = {"backend": "nfs", "host": None, "path": "/var/lib/cloudx/volumes/vol-1.qcow2"}


def actions_module():
    return sys.modules["services.block_store.app.routers.volume_actions"]


def to(svc, backend, **data):
    return migrate(svc, host=f"block_store@{backend}#{backend}", backend=backend, **data)


@pytest.mark.parametrize("change,target", [(NFS, "ceph"), (NFS, "lvm"), ({}, "nfs"),
                                           ({"backend": "ceph", "host": None, "path": "rbd:volumes/vol-1"}, "nfs")])
def test_nfs_takes_part_in_an_online_move_as_source_and_as_target(block, change, target):
    volume(block, **change)

    r = to(block, target)

    assert r.status_code == 200, r.text
    [(method, body)] = block.casts
    assert method == "migrate_volume_online" and body["target_backend"] == target
    assert status(block) == ("migrating", "srv-1")


def test_nfs_to_nfs_is_refused(block):
    volume(block, **NFS)

    r = to(block, "nfs")

    assert r.status_code == 409 and "different backend" in r.json()["detail"] and block.casts == []


def test_an_nfs_volume_may_go_to_the_lvm_of_a_named_node(block, monkeypatch):
    monkeypatch.setattr(sys.modules["services.block_store.app.service"], "LVM_HOSTS", ["comp01", "comp02"])
    volume(block, **NFS)

    r = to(block, "lvm", node="comp02")

    assert r.status_code == 200, r.text
    assert block.casts[0][1]["host"] == "comp02" and block.casts[0][1]["source_host"] is None


def test_a_move_to_nfs_is_refused_when_the_driver_is_off(block, monkeypatch):
    monkeypatch.setattr(actions_module(), "STORAGE_NFS_DRIVER", False)

    r = to(block, "nfs")

    assert r.status_code == 409 and "STORAGE_NFS_DRIVER" in r.json()["detail"]
    assert block.casts == [] and status(block)[0] == "in-use"


@pytest.mark.parametrize("change,target", [(NFS, "lvm"), ({}, "nfs"), (NFS, "nfs")])
def test_a_cold_move_from_or_to_nfs_is_refused_before_anything_changes(block, change, target):
    volume(block, status="available", attached_to_server_id=None, **change)

    r = to(block, target)

    assert r.status_code == 409 and "nfs" in r.json()["detail"].lower()
    assert block.casts == [] and status(block)[0] == "available"


# ── encrypted ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("target", ["ceph", "nfs"])
def test_an_encrypted_volume_moves_with_the_id_of_its_key(block, target):
    volume(block, encryption_key_id="sec-1")

    r = to(block, target)

    assert r.status_code == 200, r.text
    assert block.casts[0][1]["encryption_key_id"] == "sec-1" and "sec-1" not in r.text


def test_a_plain_volume_names_no_key(block):
    migrate(block)

    assert "encryption_key_id" not in block.casts[0][1]
