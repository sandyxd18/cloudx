"""While a server's root volume is migrating (copied to another backend or storage node while the guest runs), the actions
that replace, stop or move the guest's root disk answer 409: the copy follows the running guest and its last step deletes
one of the two volumes."""
import importlib

import pytest
from fastapi import HTTPException

from tests.compute import test_catalog_failures

api, _server, _status = test_catalog_failures.api, test_catalog_failures._server, test_catalog_failures._status

GUARDED = [
    ("/servers/srv1/rebuild", {"image": "img1"}),
    ("/servers/srv1/rescue", {}),
    ("/servers/srv1/resize", {"flavor": "small"}),
    ("/servers/srv1/shelve", None),
    ("/servers/srv1/migrate", {"host": "node-2"}),
    ("/servers/srv1/live-migrate", {"host": "node-2"}),
]


@pytest.fixture
def moving(api, monkeypatch):
    svc, client, casts, released = api
    _server(svc, "ACTIVE", libvirt_domain_name="cloudx-srv1")
    asked = []

    def block_get(path):
        asked.append(path)
        if path == "/volumes/vol1":
            return {"id": "vol1", "status": "migrating", "backend": "lvm"}
        return {"items": []}

    monkeypatch.setattr(svc.clients, "block_get", block_get)
    actions = importlib.import_module("services.compute.app.routers.server_actions")
    monkeypatch.setattr(actions, "image_api_url", lambda: "http://image.test")   # rebuild reads the image first
    monkeypatch.setattr(svc.clients, "api_get", lambda url, **kw: {"id": "img1"})
    return svc, client, casts, asked


@pytest.mark.parametrize("path,body", GUARDED, ids=[p.rsplit("/", 1)[-1] for p, _ in GUARDED])
def test_an_action_on_the_root_disk_waits_for_the_move(moving, path, body):
    svc, client, casts, asked = moving

    r = client.post(path, json=body)

    assert r.status_code == 409 and "root volume" in r.json()["detail"], r.text
    assert "/volumes/vol1" in asked
    assert casts == [] and _status(svc) == "ACTIVE"


def test_a_settled_root_volume_does_not_stop_the_action(moving, monkeypatch):
    svc, client, casts, asked = moving
    monkeypatch.setattr(svc.clients, "block_get", lambda path, caller=None: asked.append(path) or {"id": "vol1", "status": "in-use"})

    r = client.post("/servers/srv1/rescue", json={})

    assert "root volume" not in r.text and "/volumes/vol1" in asked


def test_no_answer_from_block_store_does_not_stop_the_action(moving, monkeypatch):
    svc, client, casts, asked = moving

    def down(path):
        raise HTTPException(status_code=502, detail="block-store is down")

    monkeypatch.setattr(svc.clients, "block_get", down)

    r = client.post("/servers/srv1/rescue", json={})

    assert "root volume" not in r.text
