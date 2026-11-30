"""POST /internal/fence for NFS volumes. Without STORAGE_NFS_FENCE_HOST (the block-store host of the worker on the NFS
server) or without the node's address there is nothing to cut: "no-fence", no worker asked, no iqn needed. With both, the
NFS server's worker blocks the node and expires its clients, once per request however many volumes it has."""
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
            if reply.get("_raise"):
                raise RuntimeError(reply["_raise"])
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


NODE = "172.20.0.178"

def second_nfs_volume(svc, db, nfs):
    """Another NFS volume row, copied from `nfs` (create_volume asks auth-api for a quota: a DNS lookup in a test)."""
    row = db.get(svc.Volume, nfs["id"])
    values = {c.name: getattr(row, c.name) for c in svc.Volume.__table__.columns}
    values.update(id="n2-id", name="n2")
    db.add(svc.Volume(**values))
    db.commit()
    return {"id": "n2-id"}


@pytest.fixture
def fence_host(monkeypatch):
    monkeypatch.setenv("STORAGE_NFS_FENCE_HOST", "ceph01")


def test_an_nfs_volume_is_fenced_on_the_fence_host(block, fence_host):
    svc, db, calls, reply, lvm, ceph, nfs = block
    reply["result"] = "ok"

    out = svc.fence({"node_address": NODE, "volume_ids": [nfs["id"]]}, db)

    assert out["results"] == {nfs["id"]: "ok"}
    assert calls == [("block-store.ceph01", "fence_nfs_client", {"address": NODE})]  # no iqn needed


def test_the_worker_answer_is_passed_on(block, fence_host):
    svc, db, calls, reply, lvm, ceph, nfs = block
    reply["result"] = "no-client"

    assert svc.fence({"node_address": NODE, "volume_ids": [nfs["id"]]}, db)["results"] == {nfs["id"]: "no-client"}


def test_two_nfs_volumes_make_one_worker_call(block, fence_host):
    svc, db, calls, reply, lvm, ceph, nfs = block
    second = second_nfs_volume(svc, db, nfs)
    reply["result"] = "ok"

    out = svc.fence({"node_address": NODE, "volume_ids": [nfs["id"], second["id"]]}, db)

    assert out["results"] == {nfs["id"]: "ok", second["id"]: "ok"}
    assert [c[1] for c in calls] == ["fence_nfs_client"]


def test_no_address_keeps_no_fence(block, fence_host):
    svc, db, calls, reply, lvm, ceph, nfs = block

    assert svc.fence({"volume_ids": [nfs["id"]]}, db)["results"] == {nfs["id"]: "no-fence"}
    assert svc.fence({"node_address": "", "volume_ids": [nfs["id"]]}, db)["results"] == {nfs["id"]: "no-fence"}
    assert calls == []


def test_no_fence_host_keeps_no_fence(block, monkeypatch):
    svc, db, calls, reply, lvm, ceph, nfs = block
    monkeypatch.delenv("STORAGE_NFS_FENCE_HOST", raising=False)

    assert svc.fence({"node_address": NODE, "volume_ids": [nfs["id"]]}, db)["results"] == {nfs["id"]: "no-fence"}
    assert calls == []


def test_a_worker_failure_is_reported_for_every_nfs_volume_after_one_call(block, fence_host):
    svc, db, calls, reply, lvm, ceph, nfs = block
    second = second_nfs_volume(svc, db, nfs)
    reply["_raise"] = "no consumer on block-store.ceph01"

    out = svc.fence({"node_address": NODE, "volume_ids": [nfs["id"], second["id"]]}, db)

    assert all(v.startswith("error: ") and "no consumer" in v for v in out["results"].values()) and len(out["results"]) == 2
    assert len(calls) == 1  # a dead worker costs one timeout, not one per volume


def test_a_mixed_request_with_the_fence_host_fences_each_volume_its_own_way(block, fence_host):
    svc, db, calls, reply, lvm, ceph, nfs = block
    reply["result"] = "ok"

    out = svc.fence({"initiator_iqn": "iqn.x", "node_address": NODE, "volume_ids": [lvm["id"], ceph["id"], nfs["id"]]}, db)

    assert out["results"] == {lvm["id"]: "ok", ceph["id"]: "ok", nfs["id"]: "ok"}
    assert [c[1] for c in calls] == ["unexport_volume", "fence_volume", "fence_nfs_client"]


def test_unfence_calls_the_worker(block, fence_host):
    svc, db, calls, reply, lvm, ceph, nfs = block

    assert svc.unfence({"address": NODE}) == {"result": "ok"}
    assert calls == [("block-store.ceph01", "unfence_nfs_client", {"address": NODE})]


def test_unfence_without_a_fence_host_or_an_address_is_no_fence(block, monkeypatch):
    svc, db, calls, reply, lvm, ceph, nfs = block
    monkeypatch.delenv("STORAGE_NFS_FENCE_HOST", raising=False)
    assert svc.unfence({"address": NODE}) == {"result": "no-fence"}

    monkeypatch.setenv("STORAGE_NFS_FENCE_HOST", "ceph01")
    assert svc.unfence({}) == {"result": "no-fence"}
    assert calls == []


def test_a_failing_unfence_is_a_502(block, fence_host):
    from fastapi import HTTPException
    svc, db, calls, reply, lvm, ceph, nfs = block
    reply["_raise"] = "worker timed out"

    with pytest.raises(HTTPException) as err:
        svc.unfence({"address": NODE})

    assert err.value.status_code == 502 and "worker timed out" in err.value.detail


def test_refence_asks_the_worker_to_block_and_expire_again(block, fence_host):
    svc, db, calls, reply, lvm, ceph, nfs = block
    reply["result"] = "no-client"

    assert svc.refence({"address": NODE}) == {"result": "no-client"}
    assert calls == [("block-store.ceph01", "fence_nfs_client", {"address": NODE})]


def test_refence_without_a_fence_host_or_an_address_is_no_fence(block, monkeypatch):
    svc, db, calls, reply, lvm, ceph, nfs = block
    monkeypatch.delenv("STORAGE_NFS_FENCE_HOST", raising=False)
    assert svc.refence({"address": NODE}) == {"result": "no-fence"}

    monkeypatch.setenv("STORAGE_NFS_FENCE_HOST", "ceph01")
    assert svc.refence({}) == {"result": "no-fence"}
    assert calls == []


def test_a_failing_refence_is_a_502(block, fence_host):
    from fastapi import HTTPException
    svc, db, calls, reply, lvm, ceph, nfs = block
    reply["_raise"] = "worker timed out"

    with pytest.raises(HTTPException) as err:
        svc.refence({"address": NODE})

    assert err.value.status_code == 502 and "worker timed out" in err.value.detail
