"""os-migrate_volume on a detached (`available`) volume: a cold copy to another backend, NFS included, sent to the worker that
can make it. os-migrate_volume_cancel on such a move only notes the request; the worker that copies reads it and stops."""
import sys
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth
from shared.internal import internal_headers
from tests.block_store import test_online_migration_api as online

block = online.block   # the fixture: a block-store app with volume v1 (LVM on stor01, attached to srv-1)
volume = online.volume

NFS = {"backend": "nfs", "host": None, "path": "/var/lib/cloudx/volumes/vol-1.qcow2"}
CEPH = {"backend": "ceph", "host": None, "path": "rbd:volumes/vol-1"}


def detached(svc, **change):
    volume(svc, **{"status": "available", "attached_to_server_id": None, **change})


def to(svc, backend):
    return TestClient(svc.app, raise_server_exceptions=False).post(
        "/volumes/v1/action", json={"os-migrate_volume": {"host": f"block_store@{backend}#{backend}"}})


def cancel(svc):
    return TestClient(svc.app, raise_server_exceptions=False).post("/volumes/v1/action", json={"os-migrate_volume_cancel": {}})


def record(svc):
    with svc.SessionLocal() as db:
        return db.get(svc.Volume, "v1")


@pytest.fixture
def lvm_nodes(monkeypatch):
    monkeypatch.setattr(sys.modules["services.block_store.app.service"], "LVM_HOSTS", ["comp01", "comp02"])


@pytest.mark.parametrize("change,target,host", [({}, "nfs", None), (NFS, "lvm", "comp01"), (NFS, "ceph", None),
                                                (CEPH, "nfs", None), ({}, "ceph", None), (CEPH, "lvm", "comp01")])
def test_a_detached_volume_moves_cold_between_lvm_ceph_and_nfs(block, lvm_nodes, change, target, host):
    detached(block, **change)

    r = to(block, target)

    assert r.status_code == 200, r.text
    assert r.json()["migration_status"] == "migrating" and r.json().get("online") is not True
    assert record(block).status == "migrating"
    [(method, body)] = block.casts
    assert method == "migrate_volume" and body["target_backend"] == target and body["backend"] == record(block).backend
    assert body["path"] == record(block).path and body["size_gb"] == 3
    assert body.get("host") == host   # an LV is made on a picked node; else the old volume's own node, or any worker


def test_an_encrypted_volume_moves_cold_with_the_id_of_its_key_and_its_types_limits(block):
    detached(block, encryption_key_id="sec-1")

    r = to(block, "nfs")

    assert r.status_code == 200, r.text
    body = block.casts[0][1]
    assert body["encryption_key_id"] == "sec-1" and "sec-1" not in r.text
    assert body["max_iops"] == 500 and body["max_throughput"] == 20


@pytest.mark.parametrize("change,target", [({}, "lvm"), (NFS, "nfs"), (CEPH, "ceph"), ({}, "iscsi")])
def test_the_same_backend_or_an_unknown_one_is_refused_without_naming_a_node(block, change, target):
    detached(block, **change)

    r = to(block, target)

    assert r.status_code == 409 and "different backend" in r.json()["detail"]
    assert block.casts == [] and record(block).status == "available"


def test_a_cold_move_to_nfs_is_refused_when_the_driver_is_off(block, monkeypatch):
    monkeypatch.setattr(online.actions_module(), "STORAGE_NFS_DRIVER", False)
    detached(block)

    r = to(block, "nfs")

    assert r.status_code == 409 and "STORAGE_NFS_DRIVER" in r.json()["detail"] and block.casts == []


@pytest.mark.parametrize("change,word", [({"multiattach": True}, "multi-attach"), ({"replication_status": "enabled"}, "replication")])
def test_multi_attach_and_replicated_volumes_are_not_moved_cold(block, change, word):
    detached(block, **change)

    r = to(block, "nfs")

    assert r.status_code == 409 and word in r.json()["detail"] and block.casts == []


def test_a_new_move_forgets_a_cancel_asked_for_an_earlier_one(block):
    detached(block, migration_cancel_requested_at=datetime(2026, 12, 16, 10, 0))

    assert to(block, "nfs").status_code == 200
    assert record(block).migration_cancel_requested_at is None


# ── cancel ────────────────────────────────────────────────────────────────────

def test_a_cold_move_is_cancelled_by_noting_it_for_the_worker(block, monkeypatch):
    sent = []
    monkeypatch.setattr(block.clients, "cast_to_compute", lambda *a: sent.append(a))
    detached(block, status="migrating")

    r = cancel(block)

    assert r.status_code == 202, r.text
    assert r.json() == {"cancel": "requested", "volume_id": "v1", "online": False}
    assert record(block).status == "migrating" and record(block).migration_cancel_requested_at is not None
    assert sent == [] and block.casts == []   # the copying worker reads the record every few seconds


def test_the_worker_reads_the_cancel_from_the_internal_record(block, monkeypatch):
    monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")
    detached(block, status="migrating")
    client = TestClient(block.app, raise_server_exceptions=False)
    assert client.get("/internal/volumes/v1", headers=internal_headers()).json()["migration_cancel_requested_at"] is None

    cancel(block)

    assert client.get("/internal/volumes/v1", headers=internal_headers()).json()["migration_cancel_requested_at"]


def test_the_project_of_the_volume_may_cancel_a_cold_move_another_does_not_see_it(block):
    detached(block, status="migrating")
    block.app.dependency_overrides[require_auth] = lambda: {"sub": "x", "role": "member", "project_id": "p2", "domain_admin": False}
    assert cancel(block).status_code == 404 and record(block).migration_cancel_requested_at is None

    block.app.dependency_overrides[require_auth] = lambda: {"sub": "m", "role": "member", "project_id": "p1", "domain_admin": False}
    assert cancel(block).status_code == 202


def test_an_available_volume_has_nothing_to_cancel(block):
    detached(block)

    r = cancel(block)

    assert r.status_code == 409 and "not migrating" in r.json()["detail"] and record(block).migration_cancel_requested_at is None
