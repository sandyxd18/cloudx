"""POST /internal/volumes/{id}/move-to-node: compute-api (dry run) and the source compute worker ask block-store to move a
stopped server's LVM volume to the node the server goes to, with the checks of the detached move."""
import pytest
from fastapi.testclient import TestClient

from tests.block_store.test_node_move_detached import change, make_block, status


@pytest.fixture
def block(monkeypatch, tmp_path):
    return make_block(monkeypatch, tmp_path)


def ask(svc, **body):
    return TestClient(svc.app, raise_server_exceptions=False).post("/internal/volumes/v1/move-to-node", json=body)


def test_a_dry_run_on_the_servers_volume_changes_nothing(block):
    change(block, status="in-use", attached_to_server_id="srv-1")

    r = ask(block, node="stor02", server_id="srv-1", dry_run=True)

    assert r.status_code == 200, r.text
    assert r.json() == {"volume_id": "v1", "node": "stor02", "dry_run": True}
    assert status(block) == "in-use" and block.casts == []


def test_a_released_volume_is_moved_by_the_target_node(block):
    r = ask(block, node="stor02", server_id="srv-1")

    assert r.status_code == 200, r.text
    assert status(block) == "migrating"
    assert block.casts == [("move_volume_to_node", {"host": "stor02", "volume_id": "v1", "size_gb": 3, "source_host": "stor01"})]


@pytest.mark.parametrize("fields,body,word", [
    ({"status": "in-use", "attached_to_server_id": "srv-2"}, {"node": "stor02", "server_id": "srv-1", "dry_run": True}, "srv-2"),
    ({"status": "in-use", "attached_to_server_id": "srv-1"}, {"node": "stor02", "server_id": "srv-1"}, "in-use"),
    ({}, {"node": "stor01", "server_id": "srv-1", "dry_run": True}, "already on stor01"),
    ({}, {"node": "comp09", "server_id": "srv-1", "dry_run": True}, "not an LVM storage node"),
    ({"multiattach": True}, {"node": "stor02", "server_id": "srv-1", "dry_run": True}, "multi-attach"),
    ({"replication_status": "enabled"}, {"node": "stor02", "server_id": "srv-1", "dry_run": True}, "replication"),
    ({"status": "migrating"}, {"node": "stor02", "server_id": "srv-1", "dry_run": True}, "migrating"),
], ids=["another-server", "still-attached", "same-node", "not-lvm-node", "multiattach", "replication", "migrating"])
def test_what_cannot_move_is_refused_with_the_reason(block, fields, body, word):
    change(block, **fields)

    r = ask(block, **body)

    assert r.status_code == 409, r.text
    assert word in r.json()["detail"]
    assert block.casts == []


def test_a_volume_with_snapshots_is_refused(block):
    with block.SessionLocal() as db:
        db.add(block.Snapshot(id="s1", name="snap", volume_id="v1", size_gb=3, status="available"))
        db.commit()

    r = ask(block, node="stor02", server_id="srv-1", dry_run=True)

    assert r.status_code == 409 and "snapshots" in r.json()["detail"]
