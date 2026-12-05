"""GET /scheduler-stats/get_pools: each LVM storage node with its size, free space and what block-store has placed on
it, for an admin (a drain picks and checks its target with it)."""
import pytest
from fastapi.testclient import TestClient
from tests.stack import fresh_service

ADMIN = {"project_id": "p", "role": "admin"}
MEMBER = {"project_id": "p", "role": "member"}


@pytest.fixture
def block(monkeypatch, tmp_path):
    monkeypatch.setenv("BLOCK_STORE_LVM_HOSTS", "node-a,node-b")
    monkeypatch.setenv("STORAGE_LVM_DRIVER", "true")
    svc = fresh_service("block_store", monkeypatch, tmp_path)
    calls = []

    class FakeRpc:
        def cast(self, *a):
            pass

        def call(self, key, method, args, timeout=None):
            calls.append((key, method))
            if key.endswith("node-b"):
                raise TimeoutError("no answer")
            return {"host": "node-a", "backend": "lvm", "total_gb": 80.0, "free_gb": 70.0}

    monkeypatch.setattr(svc.clients, "_rpc", FakeRpc())
    who = dict(ADMIN)
    from shared.auth_middleware import require_auth, require_user_or_internal
    svc.app.dependency_overrides[require_auth] = lambda: who
    svc.app.dependency_overrides[require_user_or_internal] = lambda: who
    db = svc.SessionLocal()
    db.add(svc.VolumeType(id="vt", name="default", backend="lvm", is_public=True))
    db.commit()
    svc.create_volume(svc.VolumeIn(name="v1", size_gb=5), ADMIN, db)
    yield svc, TestClient(svc.app), who, calls
    db.close()


def test_an_admin_sees_every_lvm_node(block):
    svc, client, _, calls = block

    r = client.get("/scheduler-stats/get_pools")

    assert r.status_code == 200, r.text
    pools = {p["capabilities"]["host"]: p for p in r.json()["pools"]}
    assert set(pools) == {"node-a", "node-b"}
    a = pools["node-a"]
    assert a["name"] == "node-a@lvm#lvm"
    assert (a["capabilities"]["total_capacity_gb"], a["capabilities"]["free_capacity_gb"]) == (80.0, 70.0)
    assert a["capabilities"]["volume_backend_name"] == "lvm"
    assert sum(p["capabilities"]["allocated_capacity_gb"] for p in pools.values()) == 5
    b = pools["node-b"]["capabilities"]
    assert b["free_capacity_gb"] is None and "no answer" in b["error"]
    assert {method for _, method in calls} == {"pool_stats"}


def test_a_member_is_refused(block):
    _, client, who, calls = block
    who.update(MEMBER)

    assert client.get("/scheduler-stats/get_pools").status_code == 403
    assert calls == []
