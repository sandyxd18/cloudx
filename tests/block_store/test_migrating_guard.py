"""A `migrating` volume is being copied (to another backend or node): the copy ends by deleting one of the two volumes, so
attach, extend and delete wait until it is over (409). Detach was refused already; admins keep force-delete and reset."""
import pytest
from fastapi.testclient import TestClient

from tests.block_store.test_node_move_detached import change, make_block


@pytest.fixture
def block(monkeypatch, tmp_path):
    return make_block(monkeypatch, tmp_path)


def client(svc):
    return TestClient(svc.app, raise_server_exceptions=False)


@pytest.mark.parametrize("call", [
    lambda c: c.delete("/volumes/v1"),
    lambda c: c.post("/volumes/v1/extend", json={"new_size": 5}),
    lambda c: c.post("/volumes/v1/action", json={"os-extend_volume": {"new_size": 5}}),
    lambda c: c.post("/volumes/v1/attach", json={"server": "srv-9"}),
], ids=["delete", "extend", "os-extend_volume", "attach"])
def test_a_migrating_volume_is_left_alone(block, call):
    change(block, status="migrating")

    r = call(client(block))

    assert r.status_code == 409, r.text
    assert "migrating" in r.json()["detail"]
    assert block.casts == []


def test_an_admin_can_still_force_delete_a_stuck_one(block):
    change(block, status="migrating")

    r = client(block).post("/volumes/v1/action", json={"os-force_delete": {}})

    assert r.status_code in (200, 202), r.text
