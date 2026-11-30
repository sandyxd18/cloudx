"""A change to a volume type's max_iops / max_throughput reaches the volumes of that type that are attached now:
LVM and NFS disks through the compute worker of the server's host (libvirt throttle), Ceph images through the block-store
worker. A volume that is not attached takes the limits at its next attach."""
import pytest
from fastapi.testclient import TestClient
from shared.auth_middleware import require_auth
from sqlalchemy import text
from tests.stack import fresh_service

MB = 1


@pytest.fixture
def env(monkeypatch, tmp_path):
    svc = fresh_service("block_store", monkeypatch, tmp_path)
    svc.app.dependency_overrides[require_auth] = lambda: {"project_id": "proj-1", "role": "admin"}
    compute, storage = [], []
    monkeypatch.setattr(svc.clients, "cast_to_compute", lambda host, method, payload: compute.append((host, method, payload)))
    monkeypatch.setattr(svc.clients, "cast_to_worker", lambda method, payload: storage.append((method, payload)))
    with svc.SessionLocal() as db:
        db.add_all([
            svc.VolumeType(id="vt-gold", name="gold", backend="lvm", max_iops=1000, max_throughput=50),
            svc.VolumeType(id="vt-other", name="other", backend="lvm", max_iops=10),
        ])
        db.execute(text("CREATE TABLE compute_servers (id TEXT, host TEXT, libvirt_domain_name TEXT, root_volume_id TEXT, status TEXT)"))
        db.execute(text("INSERT INTO compute_servers VALUES ('srv-1', 'comp01', 'dom-1', 'v-root', 'ACTIVE'), "
                        "('srv-nohost', NULL, NULL, NULL, 'BUILD')"))
        db.commit()
    svc.compute, svc.storage = compute, storage
    svc.client = TestClient(svc.app)
    return svc


def volume(svc, vid, vtype="gold", status="in-use", server="srv-1", backend="lvm", target=None, host="storage-a"):
    with svc.SessionLocal() as db:
        db.add(svc.Volume(id=vid, name=vid, size_gb=1, status=status, attached_to_server_id=server if status == "in-use" else None,
                          backend=backend, volume_type=vtype, target_device=target, host=host, path="/dev/vg/" + vid))
        db.commit()


def patch(svc, **body):
    r = svc.client.patch("/volume-types/gold", json=body)
    assert r.status_code == 200, r.text
    return r


def test_an_attached_data_disk_gets_the_new_limits_on_the_compute_node_of_its_server(env):
    volume(env, "v-data", target="sdb")

    patch(env, max_iops=2000)

    assert env.compute == [("comp01", "set_disk_qos", {
        "id": "srv-1", "libvirt_domain_name": "dom-1", "volume_id": "v-data", "target_dev": "sdb", "max_iops": 2000, "max_throughput": 50})]


def test_the_root_disk_is_sda(env):
    volume(env, "v-root", target=None)
    patch(env, max_throughput=80)
    assert env.compute[0][2]["target_dev"] == "sda" and env.compute[0][2]["max_throughput"] == 80


def test_a_data_disk_with_no_recorded_device_leaves_the_choice_to_the_worker(env):
    volume(env, "v-data", target=None)
    patch(env, max_iops=1)
    assert env.compute[0][2]["target_dev"] is None


def test_clearing_a_limit_sends_none(env):
    volume(env, "v-data", target="sdb")
    patch(env, max_iops=None)
    assert env.compute[0][2]["max_iops"] is None and env.compute[0][2]["max_throughput"] == 50


def test_nfs_volumes_follow_too(env):
    volume(env, "v-nfs", backend="nfs", target="sdc", host=None)
    patch(env, max_iops=7)
    assert [c[1] for c in env.compute] == ["set_disk_qos"]


def test_a_ceph_volume_is_updated_on_its_image_by_the_storage_worker_not_by_libvirt(env):
    volume(env, "v-ceph", backend="ceph", host=None)

    patch(env, max_iops=300, max_throughput=None)

    assert env.compute == []
    assert env.storage == [("set_volume_qos", {"volume_id": "v-ceph", "host": None, "max_iops": 300, "max_throughput": None})]


def test_volumes_that_are_not_attached_are_left_for_their_next_attach(env):
    volume(env, "v-free", status="available")
    patch(env, max_iops=5)
    assert env.compute == [] and env.storage == []


def test_volumes_of_other_types_are_left_alone(env):
    volume(env, "v-other", vtype="other", target="sdb")
    patch(env, max_iops=5)
    assert env.compute == []


@pytest.mark.parametrize("body", [{"description": "x"}, {"is_public": False}, {"max_iops": 1000}, {"max_iops": 1000, "max_throughput": 50}])
def test_a_patch_that_changes_no_limit_sends_nothing(env, body):
    volume(env, "v-data", target="sdb")
    patch(env, **body)
    assert env.compute == [] and env.storage == []


def test_a_server_with_no_host_yet_is_skipped_and_the_patch_still_works(env):
    volume(env, "v-data", server="srv-nohost", target="sdb")
    patch(env, max_iops=1)
    assert env.compute == []


def test_a_server_the_compute_tables_do_not_know_is_skipped(env):
    volume(env, "v-data", server="srv-gone", target="sdb")
    patch(env, max_iops=1)
    assert env.compute == []


def test_when_the_broker_is_down_the_patch_still_succeeds_and_keeps_the_new_limits(env, monkeypatch):
    volume(env, "v-data", target="sdb")

    def down(*a, **k):
        raise RuntimeError("broker unreachable")

    monkeypatch.setattr(env.clients, "cast_to_compute", down)
    r = patch(env, max_iops=42)

    assert r.json()["max_iops"] == 42
    assert env.client.get("/volume-types/gold").json()["max_iops"] == 42


def test_every_attached_volume_of_the_type_is_updated(env):
    volume(env, "v1", target="sdb")
    volume(env, "v2", target="sdc")
    volume(env, "v3", backend="ceph", host=None)
    patch(env, max_iops=3)
    assert sorted(c[2]["volume_id"] for c in env.compute) == ["v1", "v2"]
    assert [c[1]["volume_id"] for c in env.storage] == ["v3"]


def test_the_cast_goes_to_the_queue_of_the_compute_node_and_the_old_single_node_host_to_the_shared_queue(monkeypatch, tmp_path):
    svc = fresh_service("block_store", monkeypatch, tmp_path)
    sent = []

    class Rpc:
        def cast(self, queue, method, payload):
            sent.append((queue, method))

    monkeypatch.setattr(svc.clients, "_rpc", Rpc())
    svc.clients.cast_to_compute("comp01", "set_disk_qos", {"id": "s"})
    svc.clients.cast_to_compute("single-node", "set_disk_qos", {"id": "s"})
    assert sent == [("compute.comp01", "set_disk_qos"), ("compute", "set_disk_qos")]
