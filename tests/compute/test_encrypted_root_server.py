"""Servers with an encrypted root disk: `encrypted_root` asks block-store for an encrypted root volume made from the image;
rebuild and rescue are refused for such a server (rebuild would put a plain disk in place of the encrypted one). Saving
the server as an image is allowed: block-store uploads the LUKS container with a copy of its key."""
import importlib
from pathlib import Path

import pytest
from fastapi import HTTPException

from tests.compute import test_catalog_failures
from tests.stack import fresh_service

api, _server, _status = test_catalog_failures.api, test_catalog_failures._server, test_catalog_failures._status
USER = {"project_id": "proj-1", "role": "admin"}


@pytest.fixture
def compute(monkeypatch, tmp_path: Path):
    for key in ("IMAGE_API_URL", "NETWORKING_API_URL", "BLOCK_STORE_API_URL"):
        monkeypatch.setenv(key, "http://peer.test:1")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'compute.sqlite'}")
    svc = fresh_service("compute", monkeypatch, tmp_path)
    svc.bootstrap_flavors()
    roots = []

    def get(url, **kw):
        if "/internal/segment-hosts" in url:
            return {"hosts": None}
        if "/images/" in url:
            return {"id": "image-id", "name": "cirros"}
        return {"id": "network-id", "name": "net"}

    def block_post(path, payload):
        roots.append(payload)
        return {"id": f"root-{len(roots)}", "path": "/dev/vg/root", "bootable": True, "status": "creating"}

    monkeypatch.setattr(svc.clients, "api_get", get)
    monkeypatch.setattr(svc.clients, "api_post", lambda url, payload, caller=None: {
        "id": "port-1", "name": payload["name"], "mac_address": "02:00:00:00:00:01", "fixed_ip": "10.0.0.2",
        "logical_port_name": payload["name"]})
    monkeypatch.setattr(svc.clients, "block_post", block_post)
    monkeypatch.setattr(svc.clients, "cast_to_worker", lambda method, payload: None)
    db = svc.SessionLocal()
    yield svc, db, roots
    db.close()


def test_an_encrypted_root_is_asked_of_block_store(compute):
    svc, db, roots = compute
    svc.create_server(svc.ServerIn(name="vm1", image="cirros", flavor="tiny", network="net", encrypted_root=True), USER, db)
    assert roots[0]["encrypted"] is True and roots[0]["image_ref"] == "image-id" and roots[0]["bootable"] is True


def test_a_plain_root_does_not_ask_for_encryption(compute):
    svc, db, roots = compute
    svc.create_server(svc.ServerIn(name="vm1", image="cirros", flavor="tiny", network="net"), USER, db)
    assert not roots[0].get("encrypted")


def test_the_root_of_an_encrypted_image_carries_the_image_key_to_block_store(compute, monkeypatch):
    svc, db, roots = compute
    plain_get = svc.clients.api_get

    def get(url, **kw):
        if "/images/" in url:
            return {"id": "image-id", "name": "enc", "properties": {"cinder_encryption_key_id": "key-img"}}
        return plain_get(url, **kw)

    monkeypatch.setattr(svc.clients, "api_get", get)
    svc.create_server(svc.ServerIn(name="vm1", image="enc", flavor="tiny", network="net"), USER, db)
    assert roots[0]["image_encryption_key_id"] == "key-img"


def test_a_plain_image_sends_no_image_key(compute):
    svc, db, roots = compute
    svc.create_server(svc.ServerIn(name="vm1", image="cirros", flavor="tiny", network="net"), USER, db)
    assert "image_encryption_key_id" not in roots[0]


def test_encrypted_root_with_a_boot_volume_is_refused(compute):
    svc, db, roots = compute
    with pytest.raises(HTTPException) as e:
        svc.create_server(svc.ServerIn(name="vm1", boot_volume="data", flavor="tiny", network="net", encrypted_root=True), USER, db)
    assert e.value.status_code == 400 and "boot volume" in e.value.detail and roots == []


REFUSED = [("/servers/srv1/rebuild", {"image": "img1"}), ("/servers/srv1/rescue", {})]


@pytest.fixture
def encrypted(api, monkeypatch):
    svc, client, casts, released = api
    _server(svc, "ACTIVE", libvirt_domain_name="cloudx-srv1")
    root = {"id": "vol1", "status": "in-use", "backend": "lvm", "encrypted": True}
    monkeypatch.setattr(svc.clients, "block_get", lambda path, caller=None: root if path == "/volumes/vol1" else {"items": []})
    actions = importlib.import_module("services.compute.app.routers.server_actions")
    monkeypatch.setattr(actions, "image_api_url", lambda: "http://image.test")
    monkeypatch.setattr(svc.clients, "api_get", lambda url, **kw: {"id": "img1", "items": []})
    monkeypatch.setattr(svc.clients, "block_post", lambda *a, **k: pytest.fail("block-store was asked to upload"))
    return svc, client, casts, root


@pytest.mark.parametrize("path,body", REFUSED, ids=[p.rsplit("/", 1)[-1] for p, _ in REFUSED])
def test_what_an_encrypted_root_cannot_do_yet_is_refused(encrypted, path, body):
    svc, client, casts, root = encrypted
    r = client.post(path, json=body)
    assert r.status_code == 409 and "encrypted" in r.json()["detail"], r.text
    assert casts == [] and _status(svc) == "ACTIVE"


def test_a_plain_root_may_be_rescued(encrypted):
    svc, client, casts, root = encrypted
    root["encrypted"] = False
    r = client.post("/servers/srv1/rescue", json={})
    assert "encrypted" not in r.text


def test_rebuild_is_refused_when_block_store_cannot_say_whether_the_root_is_encrypted(encrypted, monkeypatch):
    svc, client, casts, root = encrypted

    def down(path, caller=None):
        raise HTTPException(status_code=502, detail="block-store is down")

    monkeypatch.setattr(svc.clients, "block_get", down)
    r = client.post("/servers/srv1/rebuild", json={"image": "img1"})
    assert r.status_code == 503 and casts == []


def test_a_server_with_an_encrypted_root_is_saved_as_an_image(encrypted, monkeypatch):
    svc, client, casts, root = encrypted
    posted = []
    monkeypatch.setattr(svc.clients, "block_post", lambda path, payload: posted.append((path, payload)) or {"id": "snap-1"})

    r = client.post("/servers/srv1/snapshots", json={"name": "snap-1"})

    assert r.status_code == 202, r.text
    assert posted == [("/volumes/vol1/upload-image", {"image_name": "snap-1", "project_id": posted[0][1]["project_id"]})]
