"""os-migrate_volume_cancel: an online move (a volume `migrating` while attached to a server) is stopped before its pivot by
the compute worker of the server's node; the answer only says the cancel was asked for."""
from fastapi.testclient import TestClient

from shared.auth_middleware import require_auth
from tests.block_store import test_online_migration_api as online

block = online.block     # the fixture: a block-store app with volume v1 attached to srv-1 on comp01
volume = online.volume


def cancel(svc, ref="v1"):
    return TestClient(svc.app, raise_server_exceptions=False).post(f"/volumes/{ref}/action", json={"os-migrate_volume_cancel": {}})


def capture(svc, monkeypatch):
    svc.compute_casts = []
    monkeypatch.setattr(svc.clients, "cast_to_compute", lambda host, method, payload: svc.compute_casts.append((host, method, payload)))
    return svc


def state(svc):
    with svc.SessionLocal() as db:
        v = db.get(svc.Volume, "v1")
        return v.status, v.attached_to_server_id


def test_a_running_online_move_is_cancelled_by_the_compute_worker_of_the_servers_node(block, monkeypatch):
    capture(block, monkeypatch)
    volume(block, status="migrating")

    r = cancel(block)

    assert r.status_code == 202, r.text
    assert r.json() == {"cancel": "requested", "volume_id": "v1"}
    assert block.compute_casts == [("comp01", "cancel_volume_migration", {"volume_id": "v1", "id": "srv-1"})]
    assert state(block) == ("migrating", "srv-1")   # the workers put it back when the copy has stopped


def test_a_volume_that_is_not_migrating_has_nothing_to_cancel(block, monkeypatch):
    capture(block, monkeypatch)

    r = cancel(block)

    assert r.status_code == 409 and "not migrating" in r.json()["detail"]
    assert block.compute_casts == []


def test_a_cold_move_is_not_covered(block, monkeypatch):
    capture(block, monkeypatch)
    volume(block, status="migrating", attached_to_server_id=None)

    r = cancel(block)

    assert r.status_code == 409 and "cold" in r.json()["detail"]
    assert block.compute_casts == []


def test_a_server_without_a_node_cannot_be_reached(block, monkeypatch):
    capture(block, monkeypatch)
    volume(block, status="migrating")
    block.server["host"] = None

    r = cancel(block)

    assert r.status_code == 409 and block.compute_casts == []


def test_the_project_of_the_volume_may_cancel(block, monkeypatch):
    capture(block, monkeypatch)
    volume(block, status="migrating")
    block.app.dependency_overrides[require_auth] = lambda: {"sub": "m", "role": "member", "project_id": "p1", "domain_admin": False}

    assert cancel(block).status_code == 202


def test_another_project_does_not_see_the_volume(block, monkeypatch):
    capture(block, monkeypatch)
    volume(block, status="migrating")
    block.app.dependency_overrides[require_auth] = lambda: {"sub": "x", "role": "member", "project_id": "p2", "domain_admin": False}

    assert cancel(block).status_code == 404 and block.compute_casts == []
