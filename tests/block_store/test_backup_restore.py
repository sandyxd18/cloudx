"""A restore is a new volume like any other (quota, name), and the backup stays while it is being read."""
import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth
from tests.block_store.test_volume_quota import Limits
from tests.stack import fresh_service


@pytest.fixture
def block(monkeypatch, tmp_path):
    svc = fresh_service("block_store", monkeypatch, tmp_path)
    svc.app.dependency_overrides[require_auth] = lambda: {"sub": "u", "role": "member", "project_id": "p1"}
    svc.casts = []
    monkeypatch.setattr(svc.clients, "cast_to_worker", lambda method, args, **k: svc.casts.append(method))
    monkeypatch.setattr(svc.service, "internal_headers", lambda: {})
    svc.limit = lambda gb: monkeypatch.setattr(svc.service.requests, "get", lambda *x, **k: Limits(gb))
    svc.limit(10)
    with svc.SessionLocal() as db:
        db.add(svc.VolumeType(name="fast", backend="lvm"))
        db.add(svc.VolumeBackup(id="b1", name="nightly", volume_id="v1", size_gb=3, status="available", backend="ceph", project_id="p1", object_key="k"))
        db.commit()
    svc.client = TestClient(svc.app, raise_server_exceptions=False)
    return svc


def restore(svc, **body):
    return svc.client.post("/backups/b1/restore", json=body)


def status(svc, volume, value):
    with svc.SessionLocal() as db:
        db.get(svc.Volume, volume).status = value
        db.commit()


def test_a_backup_stays_while_a_volume_is_being_made_from_it(block):
    first, second = restore(block, name="one").json(), restore(block, name="two").json()   # two at once are fine
    r = block.client.delete("/backups/b1")
    assert r.status_code == 409 and "'one'" in r.json()["detail"], r.text
    status(block, first["id"], "available")
    assert "'two'" in block.client.delete("/backups/b1").json()["detail"]
    assert block.client.get("/backups/b1").json()["status"] == "available" and block.casts == ["restore_backup"] * 2
    status(block, second["id"], "error")
    assert block.client.delete("/backups/b1").status_code == 202 and block.casts[-1] == "delete_backup"
    assert restore(block, name="three").status_code == 409


def test_a_volume_that_nobody_finishes_can_be_deleted_and_lets_the_backup_go(block):
    made = restore(block).json()
    assert block.client.delete(f"/volumes/{made['id']}").status_code < 300
    assert block.client.delete("/backups/b1").status_code == 202


def test_a_restored_volume_names_its_backup(block):
    made = restore(block).json()
    assert made["backup_id"] == "b1"


def test_a_restore_counts_for_the_quota(block):
    block.limit(5)
    assert restore(block, name="one").status_code == 202
    r = restore(block, name="two")
    assert r.status_code == 413 and "6/5 GB" in r.json()["detail"], r.text
    assert block.casts == ["restore_backup"]


def test_the_name_of_a_restore_is_free_or_refused(block):
    assert restore(block).status_code == 202
    r = restore(block)   # restore-nightly again
    assert r.status_code == 409 and "restore-nightly" in r.json()["detail"], r.text
