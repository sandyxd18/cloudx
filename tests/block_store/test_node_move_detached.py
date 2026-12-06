"""os-migrate_volume with `node` on a detached LVM volume (admin): the volume is `migrating` and the target node's worker
copies it from the source node."""
import pytest
from fastapi.testclient import TestClient
from shared.auth_middleware import require_auth
from tests.stack import fresh_service

ADMIN = {"sub": "u", "role": "admin", "project_id": "p1", "domain_admin": False}


def make_block(monkeypatch, tmp_path):
    """block-store with one detached LVM volume v1 on stor01 and casts recorded (other test modules use it too)."""
    monkeypatch.setenv("BLOCK_STORE_LVM_HOSTS", "stor01,stor02")
    svc = fresh_service("block_store", monkeypatch, tmp_path)
    who = dict(ADMIN)
    svc.app.dependency_overrides[require_auth] = lambda: who
    with svc.SessionLocal() as db:
        db.add(svc.Volume(id="v1", name="data", size_gb=3, status="available", project_id="p1", backend="lvm", host="stor01",
                          path="/dev/vg/vol-1"))
        db.commit()
    svc.casts, svc.who = [], who
    monkeypatch.setattr(svc.clients, "cast_to_worker", lambda method, payload: svc.casts.append((method, payload)))
    return svc


@pytest.fixture
def block(monkeypatch, tmp_path):
    return make_block(monkeypatch, tmp_path)


def move(svc, node="stor02"):
    body = {"os-migrate_volume": {"host": "block_store@lvm#lvm", "backend": "lvm", "node": node}}
    return TestClient(svc.app, raise_server_exceptions=False).post("/volumes/v1/action", json=body)


def change(svc, **fields):
    with svc.SessionLocal() as db:
        v = db.get(svc.Volume, "v1")
        for k, val in fields.items():
            setattr(v, k, val)
        db.commit()


def status(svc):
    with svc.SessionLocal() as db:
        return db.get(svc.Volume, "v1").status


def test_a_detached_volume_is_copied_by_the_target_nodes_worker(block):
    r = move(block)

    assert r.status_code == 200, r.text
    assert r.json()["migration_status"] == "migrating" and r.json()["online"] is False
    assert status(block) == "migrating"
    [(method, body)] = block.casts
    assert method == "move_volume_to_node"
    assert body == {"host": "stor02", "volume_id": "v1", "size_gb": 3, "source_host": "stor01"}


@pytest.mark.parametrize("fields,node,word", [
    ({}, "stor01", "already on stor01"),
    ({}, "comp09", "not an LVM storage node"),
    ({"backend": "ceph", "host": None}, "stor02", "LVM volume"),
    ({"replication_status": "enabled"}, "stor02", "replication"),
    ({"multiattach": True}, "stor02", "multi-attach"),
])
def test_what_cannot_move_is_refused_and_stays_available(block, fields, node, word):
    change(block, **fields)

    r = move(block, node)

    assert r.status_code == 409 and word in r.json()["detail"], r.text
    assert status(block) == "available" and block.casts == []


def test_a_volume_with_snapshots_is_refused(block):
    with block.SessionLocal() as db:
        db.add(block.Snapshot(id="s1", name="s1", volume_id="v1", size_gb=3, status="available"))
        db.commit()

    r = move(block)

    assert r.status_code == 409 and "snapshots" in r.json()["detail"]
    assert block.casts == []


def test_only_an_admin_names_the_node(block):
    block.who.update(role="member")

    r = move(block)

    assert r.status_code == 403 and block.casts == []
