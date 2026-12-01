"""Encrypted data volumes: the API keeps only the id of a key held by key-manager, passes that id to the workers, and
refuses what an encrypted volume cannot do yet."""
import importlib

import pytest
from fastapi import HTTPException
from tests.block_store import test_clone

block = test_clone.block
USER = {"project_id": "proj-1", "role": "admin"}
KEY = "sec-abc123"


@pytest.fixture
def enc(block, monkeypatch):
    svc, db, casts = block
    keys = importlib.import_module("services.block_store.app.keys")
    calls = {"create": [], "delete": []}
    monkeypatch.setattr(keys, "create", lambda project_id, name: calls["create"].append((project_id, name)) or KEY)
    monkeypatch.setattr(keys, "delete", lambda key_id: calls["delete"].append(key_id))
    return svc, db, casts, calls, keys


def _encrypted_volume(svc, db, vid="e1", name="secret", status="available", key=KEY):
    db.add(svc.Volume(id=vid, name=name, size_gb=5, status=status, path=f"/dev/vg/{name}", backend="lvm",
                      project_id="proj-1", encryption_key_id=key))
    db.commit()


def test_encrypted_create_stores_the_key_id_and_casts_only_the_id(enc):
    svc, db, casts, calls, _ = enc
    out = svc.create_volume(svc.VolumeIn(name="e", size_gb=5, encrypted=True), USER, db)
    assert calls["create"] == [("proj-1", "volume-e")]
    assert db.get(svc.Volume, out["id"]).encryption_key_id == KEY
    method, payload = casts[-1]
    assert method == "create_volume" and payload["encryption_key_id"] == KEY
    assert not any("passphrase" in k or "payload" in k for k in payload)
    assert out["encrypted"] is True and "encryption_key_id" not in out


def test_a_plain_volume_does_not_touch_key_manager(enc):
    svc, db, casts, calls, _ = enc
    out = svc.create_volume(svc.VolumeIn(name="plain", size_gb=5), USER, db)
    assert calls["create"] == [] and "encryption_key_id" not in casts[-1][1]
    assert out["encrypted"] is False


def test_the_os_dict_says_encrypted(enc):
    svc, db, *_ = enc
    _encrypted_volume(svc, db)
    assert svc.volume_to_os_dict(db.get(svc.Volume, "e1"))["encrypted"] is True
    assert svc.volume_to_os_dict(db.get(svc.Volume, "v1"))["encrypted"] is False


@pytest.mark.parametrize("extra", [{"image": "ubuntu"}, {"bootable": True}])
def test_an_encrypted_volume_cannot_come_from_an_image_or_be_bootable(enc, extra):
    svc, db, casts, calls, _ = enc
    with pytest.raises(HTTPException) as e:
        svc.create_volume(svc.VolumeIn(name="x", size_gb=5, encrypted=True, **extra), USER, db)
    assert e.value.status_code == 400 and "encrypted" in e.value.detail
    assert calls["create"] == [] and casts == []


def test_key_manager_failure_leaves_no_volume(enc, monkeypatch):
    svc, db, casts, calls, keys = enc

    def down(project_id, name):
        raise HTTPException(status_code=502, detail="key-manager unreachable")

    monkeypatch.setattr(keys, "create", down)
    with pytest.raises(HTTPException) as e:
        svc.create_volume(svc.VolumeIn(name="e", size_gb=5, encrypted=True), USER, db)
    assert e.value.status_code == 502
    assert svc.get_volume(db, "e") is None and casts == []


def test_a_failed_record_gives_the_new_key_back(enc, monkeypatch):
    svc, db, casts, calls, _ = enc
    monkeypatch.setattr(svc.clients, "cast_to_worker", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("rabbit down")))
    with pytest.raises(RuntimeError):
        svc.create_volume(svc.VolumeIn(name="e", size_gb=5, encrypted=True), USER, db)
    assert calls["delete"] == [KEY]


def test_a_clone_reuses_the_key_and_stays_encrypted(enc):
    svc, db, casts, calls, _ = enc
    _encrypted_volume(svc, db)
    out = svc.create_volume(svc.VolumeIn(name="c", size_gb=5, source_volume="secret"), USER, db)
    assert calls["create"] == [] and casts[-1][1]["encryption_key_id"] == KEY
    assert db.get(svc.Volume, out["id"]).encryption_key_id == KEY


def test_asking_for_encryption_on_a_clone_of_a_plain_volume_is_refused(enc):
    svc, db, *_ = enc
    with pytest.raises(HTTPException) as e:
        svc.create_volume(svc.VolumeIn(name="c", size_gb=5, source_volume="src", encrypted=True), USER, db)
    assert e.value.status_code == 400


def test_a_snapshot_remembers_the_key_and_a_restore_reuses_it(enc):
    svc, db, casts, calls, _ = enc
    _encrypted_volume(svc, db)
    snap = svc.create_volume_snapshot("secret", svc.SnapshotIn(name="es"), USER, db)
    assert db.get(svc.Snapshot, snap["id"]).encryption_key_id == KEY
    row = db.get(svc.Snapshot, snap["id"])
    row.status, row.path = "available", "/dev/vg/es"
    db.commit()
    out = svc.create_volume(svc.VolumeIn(name="r", size_gb=5, snapshot="es"), USER, db)
    assert casts[-1][1]["encryption_key_id"] == KEY and db.get(svc.Volume, out["id"]).encryption_key_id == KEY


def test_release_keeps_a_key_that_another_volume_or_snapshot_still_uses(enc):
    svc, db, casts, calls, keys = enc
    _encrypted_volume(svc, db, "e1", "one")
    _encrypted_volume(svc, db, "e2", "two")
    assert keys.release(db, KEY, volume_id="e1") is False and calls["delete"] == []
    db.delete(db.get(svc.Volume, "e2"))
    db.add(svc.Snapshot(id="s9", name="s9", volume_id="e1", size_gb=5, status="available", path="p", backend="lvm",
                        encryption_key_id=KEY))
    db.commit()
    assert keys.release(db, KEY, volume_id="e1") is False
    assert keys.release(db, KEY, volume_id="e1", snapshot_id="s9") is True and calls["delete"] == [KEY]


def test_deleting_the_last_user_of_a_key_deletes_it(enc):
    svc, db, casts, calls, _ = enc
    _encrypted_volume(svc, db)
    svc.delete_volume("secret", USER, db)
    assert calls["delete"] == [KEY] and casts[-1][0] == "delete_volume"


def test_deleting_a_plain_volume_never_calls_key_manager(enc):
    svc, db, casts, calls, _ = enc
    db.add(svc.Volume(id="p1", name="plain", size_gb=1, status="available", path="/dev/vg/plain", backend="lvm", project_id="proj-1"))
    db.commit()
    svc.delete_volume("plain", USER, db)
    assert calls["delete"] == [] and casts[-1][0] == "delete_volume"


@pytest.mark.parametrize("call", ["extend", "action_extend", "retype", "backup", "replication"])
def test_what_encrypted_volumes_cannot_do_yet_is_refused(enc, call):
    svc, db, casts, calls, _ = enc
    _encrypted_volume(svc, db)
    attempts = {
        "extend": lambda: svc.extend_volume("secret", {"new_size": 10}, USER, db),
        "action_extend": lambda: svc.volume_action("secret", {"os-extend_volume": {"new_size": 10}}, USER, db),
        "retype": lambda: svc.volume_action("secret", {"os-retype": {"new_type": "default"}}, USER, db),
        "backup": lambda: svc.backup_volume("secret", svc.BackupIn(name="b"), USER, db),
        "replication": lambda: svc.enable_volume_replication("secret", svc.ReplicationEnableIn(target="peer"), USER, db),
    }
    with pytest.raises(HTTPException) as e:
        attempts[call]()
    assert e.value.status_code in (400, 409) and "encrypted" in e.value.detail
    assert casts == []


def test_attach_passes_the_key_id_to_compute_only_when_set(enc, monkeypatch):
    svc, db, casts, calls, _ = enc
    volumes = importlib.import_module("services.block_store.app.routers.volumes")
    posts = []

    class Ok:
        status_code = 200
        text = ""

    monkeypatch.setattr(volumes.requests, "post", lambda url, **kw: posts.append(kw["json"]) or Ok())
    monkeypatch.setattr(volumes, "get_server", lambda ref: {"id": "srv1", "name": "vm", "status": "ACTIVE", "project_id": "proj-1"})
    monkeypatch.setattr(volumes, "compute_api_url", lambda: "http://compute.test")
    monkeypatch.setattr(volumes, "server_locked", lambda server_id: False)
    _encrypted_volume(svc, db)
    volumes.attach_volume("secret", svc.AttachIn(server="vm"), USER, db)
    volumes.attach_volume("src", svc.AttachIn(server="vm"), USER, db)
    assert posts[0]["encryption_key_id"] == KEY
    assert "encryption_key_id" not in posts[1]
    volumes.detach_volume("secret", USER, db)
    assert posts[2]["encryption_key_id"] == KEY


def test_the_internal_lookup_hands_the_key_id_to_services_only_for_encrypted_volumes(enc):
    svc, db, *_ = enc
    volumes = importlib.import_module("services.block_store.app.routers.volumes")
    _encrypted_volume(svc, db)
    assert volumes.get_volume_internal("secret", db)["encryption_key_id"] == KEY
    assert "encryption_key_id" not in volumes.get_volume_internal("src", db)
