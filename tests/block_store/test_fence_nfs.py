"""POST /internal/fence for NFS volumes: nothing to revoke per node, so no worker is asked and no iqn is needed."""
import pytest
from tests.stack import fresh_service

ADMIN = {"project_id": "p", "role": "admin"}


@pytest.fixture
def block(monkeypatch, tmp_path):
    monkeypatch.setenv("BLOCK_STORE_LVM_HOSTS", "node-a,node-b")
    monkeypatch.setenv("STORAGE_LVM_DRIVER", "true")
    svc = fresh_service("block_store", monkeypatch, tmp_path)
    calls, reply = [], {}

    class FakeRpc:
        def cast(self, *a):
            pass

        def call(self, key, method, args, timeout=None):
            calls.append((key, method, args))
            return dict(reply)

    monkeypatch.setattr(svc.clients, "_rpc", FakeRpc())
    db = svc.SessionLocal()
    db.add(svc.VolumeType(id="vt", name="default", backend="lvm", is_public=True))
    db.commit()
    lvm = svc.create_volume(svc.VolumeIn(name="l", size_gb=1), ADMIN, db)
    ceph = svc.create_volume(svc.VolumeIn(name="c", size_gb=1), ADMIN, db)
    nfs = svc.create_volume(svc.VolumeIn(name="n", size_gb=1), ADMIN, db)
    for vol, backend in ((ceph, "ceph"), (nfs, "NFS")):
        row = db.get(svc.Volume, vol["id"])
        row.backend, row.host = backend, None
    db.commit()
    yield svc, db, calls, reply, lvm, ceph, nfs
    db.close()


def test_an_nfs_volume_answers_no_fence_asks_no_worker_and_needs_no_iqn(block):
    svc, db, calls, reply, lvm, ceph, nfs = block
    assert svc.fence({"volume_ids": [nfs["id"]]}, db)["results"] == {nfs["id"]: "no-fence"}
    assert calls == []


def test_a_mixed_request_fences_each_volume_its_own_way(block):
    svc, db, calls, reply, lvm, ceph, nfs = block
    reply["result"] = "no-watcher"
    out = svc.fence({"initiator_iqn": "iqn.x", "volume_ids": [lvm["id"], ceph["id"], nfs["id"]]}, db)
    assert out["results"] == {lvm["id"]: "ok", ceph["id"]: "no-watcher", nfs["id"]: "no-fence"}
    assert [c[1] for c in calls] == ["unexport_volume", "fence_volume"]  # none for the NFS volume
