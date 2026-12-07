"""A backup reads a snapshot it made of the volume: a delete or a move meanwhile fails on it or leaves the old volume behind."""
import pytest
from fastapi.testclient import TestClient

from tests.block_store.test_node_move_detached import change, make_block, move


@pytest.fixture
def block(monkeypatch, tmp_path):
    svc = make_block(monkeypatch, tmp_path)
    svc.server = {"id": "srv-1", "status": "ACTIVE", "host": "comp01", "libvirt_domain_name": "d", "root_volume_id": "r", "locked": False}
    monkeypatch.setattr(svc.clients, "server_placement", lambda sid: dict(svc.server))
    return svc


def add_backup(svc, status):
    with svc.SessionLocal() as db:
        db.add(svc.VolumeBackup(id="b1", name="nightly", volume_id="v1", size_gb=3, status=status, backend="lvm"))
        db.commit()


def act(svc, **body):
    return TestClient(svc.app, raise_server_exceptions=False).post("/volumes/v1/action", json=body)


CALLS = {
    "delete": lambda svc: TestClient(svc.app, raise_server_exceptions=False).delete("/volumes/v1"),
    "force-delete": lambda svc: act(svc, **{"os-force_delete": {}}),
    "node-move": move,
    "cold-move": lambda svc: act(svc, **{"os-migrate_volume": {"host": "block_store@ceph#ceph"}}),
    "online-move": lambda svc: change(svc, status="in-use", attached_to_server_id="srv-1", target_device="sdb")
    or act(svc, **{"os-migrate_volume": {"host": "block_store@ceph#ceph"}}),
}


@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS.keys())
def test_it_waits_for_the_backup(block, call):
    add_backup(block, "creating")
    r = call(block)
    assert r.status_code == 409 and "nightly" in r.json()["detail"], r.text
    assert block.casts == []


@pytest.mark.parametrize("status", ["available", "error", "deleting"])
@pytest.mark.parametrize("call", CALLS.values(), ids=CALLS.keys())
def test_a_backup_that_is_done_is_no_reason(block, call, status):
    add_backup(block, status)
    r = call(block)
    assert r.status_code < 300, r.text
