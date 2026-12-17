"""Encrypted data volumes: the API keeps only the id of a key held by key-manager, passes that id to the workers, and
refuses what an encrypted volume cannot do yet."""
import importlib

import pytest
from fastapi import HTTPException
from tests.block_store import test_clone

block = test_clone.block
USER = {"project_id": "proj-1", "role": "admin"}
KEY = "sec-abc123"
IMAGES = {"cirros": {"id": "img-1", "properties": {}},
          "enc-img": {"id": "img-enc", "properties": {"cinder_encryption_key_id": "key-img"}}}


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


@pytest.fixture
def image_ok(enc, monkeypatch):
    vols = importlib.import_module("services.block_store.app.routers.volumes")
    service = importlib.import_module("services.block_store.app.service")
    monkeypatch.setattr(vols, "resolve_readable_image", lambda ref, current: dict(IMAGES[ref]))
    monkeypatch.setattr(service, "image_api_url", lambda: "http://image:8002")
    return enc


def test_an_encrypted_volume_from_an_image_is_bootable_and_casts_the_key_with_the_image(image_ok):
    svc, db, casts, calls, _ = image_ok
    out = svc.create_volume(svc.VolumeIn(name="root", size_gb=5, image="cirros", encrypted=True), USER, db)
    vol = db.get(svc.Volume, out["id"])
    assert vol.encryption_key_id == KEY and vol.bootable is True and calls["create"] == [("proj-1", "volume-root")]
    method, payload = casts[-1]
    assert method == "create_volume" and payload["image_ref"] == "img-1" and payload["encryption_key_id"] == KEY
    assert payload["bootable"] is True


def test_an_encrypted_blank_volume_may_be_bootable(enc):
    svc, db, casts, calls, _ = enc
    out = svc.create_volume(svc.VolumeIn(name="b", size_gb=5, encrypted=True, bootable=True), USER, db)
    assert db.get(svc.Volume, out["id"]).bootable is True and casts[-1][1]["encryption_key_id"] == KEY


def test_the_internal_create_makes_an_encrypted_root_volume(image_ok):
    svc, db, casts, calls, _ = image_ok
    out = svc.create_volume_internal(svc.VolumeInternalIn(name="vm-root-1", size_gb=5, image_ref="img-1", bootable=True,
                                                          encrypted=True, project_id="proj-1"), db)
    vol = db.get(svc.Volume, out["id"])
    assert vol.encryption_key_id == KEY and vol.bootable and casts[-1][1]["encryption_key_id"] == KEY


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


def test_deleting_an_encrypted_root_volume_when_its_server_goes_deletes_the_key(enc):
    """Compute-worker deletes a server's root volume through the internal endpoint; the lab found the key left behind."""
    svc, db, casts, calls, _ = enc
    _encrypted_volume(svc, db)
    svc.delete_volume_internal("e1", db)
    assert calls["delete"] == [KEY] and casts[-1][0] == "delete_volume"


def test_the_internal_delete_keeps_a_key_a_clone_still_uses(enc):
    svc, db, casts, calls, _ = enc
    _encrypted_volume(svc, db)
    _encrypted_volume(svc, db, vid="e2", name="clone")
    svc.delete_volume_internal("e1", db)
    assert calls["delete"] == []


def test_deleting_a_plain_volume_never_calls_key_manager(enc):
    svc, db, casts, calls, _ = enc
    db.add(svc.Volume(id="p1", name="plain", size_gb=1, status="available", path="/dev/vg/plain", backend="lvm", project_id="proj-1"))
    db.commit()
    svc.delete_volume("plain", USER, db)
    assert calls["delete"] == [] and casts[-1][0] == "delete_volume"


def _detached_plain(svc, db):
    db.query(svc.Snapshot).delete()
    db.commit()


def _retype(svc, db, ref, **body):
    return svc.volume_action(ref, {"os-retype": body}, USER, db)


@pytest.fixture
def types(enc):
    svc, db, *_ = enc
    db.add(svc.VolumeType(id="vt2", name="fast", backend="lvm", is_public=True, lvm_type="thin"))
    db.commit()
    return enc


def test_an_encrypted_volume_changes_type_without_a_copy(types):
    svc, db, casts, calls, _ = types
    _encrypted_volume(svc, db)
    assert _retype(svc, db, "secret", new_type="fast")["volume_type"] == "fast"
    assert casts == [] and db.get(svc.Volume, "e1").encryption_key_id == KEY


def test_encrypting_a_volume_makes_a_key_first_and_casts_the_copy(types):
    svc, db, casts, calls, _ = types
    _detached_plain(svc, db)
    out = _retype(svc, db, "src", new_type="fast", encrypted=True)
    vol = db.get(svc.Volume, "v1")
    assert out["status"] == "retyping" and vol.status == "retyping" and vol.encryption_key_id is None
    assert calls["create"] == [("proj-1", "volume-src")]
    method, payload = casts[-1]
    assert method == "retype_volume" and payload["new_key_id"] == KEY and payload.get("old_key_id") is None
    assert payload["new_type"] == "fast" and payload["lvm_type"] == "thin" and payload["path"] == "/dev/vg/src"


def test_decrypting_a_volume_casts_the_old_key_and_no_new_one(types):
    svc, db, casts, calls, _ = types
    _encrypted_volume(svc, db)
    _retype(svc, db, "secret", new_type="default", encrypted=False)
    method, payload = casts[-1]
    assert method == "retype_volume" and payload["old_key_id"] == KEY and payload.get("new_key_id") is None
    assert calls["create"] == []


def test_asking_for_the_encryption_a_volume_has_is_only_a_type_change(types):
    svc, db, casts, calls, _ = types
    _retype(svc, db, "src", new_type="fast", encrypted=False)
    assert casts == [] and calls["create"] == []


@pytest.mark.parametrize("state", ["in-use", "snapshot", "backup"])
def test_changing_the_encryption_is_refused_unless_the_volume_is_detached_and_alone(types, state):
    svc, db, casts, calls, _ = types
    vol = db.get(svc.Volume, "v1")
    if state == "in-use":
        vol.status, vol.attached_to_server_id = "in-use", "srv-1"
    elif state == "backup":
        db.query(svc.Snapshot).delete()
        db.add(svc.VolumeBackup(id="b1", name="bk", volume_id="v1", size_gb=5, status="creating", backend="lvm",
                                project_id="proj-1"))
    db.commit()   # "snapshot": the fixture's volume v1 has snapshots
    with pytest.raises(HTTPException) as e:
        _retype(svc, db, "src", new_type="fast", encrypted=True)
    assert e.value.status_code == 409 and calls["create"] == [] and casts == []
    assert db.get(svc.Volume, "v1").status == ("in-use" if state == "in-use" else "available")


def test_the_worker_reporting_success_swaps_the_key_and_type_and_releases_the_old_key(types):
    svc, db, casts, calls, _ = types
    _encrypted_volume(svc, db)
    _retype(svc, db, "secret", new_type="fast", encrypted=False)
    svc.volume_retyped("e1", svc.RetypedIn(ok=True, path="/dev/vg/vol-e1", new_type="fast", old_key_id=KEY), db)
    vol = db.get(svc.Volume, "e1")
    assert (vol.status, vol.volume_type, vol.encryption_key_id, vol.path) == ("available", "fast", None, "/dev/vg/vol-e1")
    assert calls["delete"] == [KEY]


def test_a_failed_copy_keeps_the_volume_as_it_was_and_gives_the_new_key_back(types):
    svc, db, casts, calls, _ = types
    _detached_plain(svc, db)
    _retype(svc, db, "src", new_type="fast", encrypted=True)
    svc.volume_retyped("v1", svc.RetypedIn(ok=False, error="qemu-img failed", new_type="fast", new_key_id=KEY), db)
    vol = db.get(svc.Volume, "v1")
    assert (vol.status, vol.encryption_key_id) == ("available", None) and vol.volume_type != "fast"
    assert "qemu-img failed" in vol.error_message and calls["delete"] == [KEY]


def test_a_report_for_a_volume_that_is_not_retyping_changes_nothing(types):
    svc, db, casts, calls, _ = types
    with pytest.raises(HTTPException) as e:
        svc.volume_retyped("v1", svc.RetypedIn(ok=True, path="/x", new_type="fast", new_key_id="other"), db)
    assert e.value.status_code == 409 and db.get(svc.Volume, "v1").encryption_key_id is None


def test_another_project_cannot_retype(types):
    svc, db, casts, calls, _ = types
    with pytest.raises(HTTPException) as e:
        svc.volume_action("src", {"os-retype": {"new_type": "fast", "encrypted": True}}, {"project_id": "proj-2", "role": "member"}, db)
    assert e.value.status_code == 404 and calls["create"] == [] and casts == []


def test_attach_passes_the_key_id_to_compute_only_when_set(enc, monkeypatch):
    svc, db, casts, calls, _ = enc
    volumes = importlib.import_module("services.block_store.app.routers.volumes")
    posts = []

    class Ok:
        status_code = 200
        text = ""

    monkeypatch.setattr(volumes.requests, "post", lambda url, **kw: posts.append(kw["json"]) or Ok())
    monkeypatch.setattr(volumes, "get_server", lambda ref, current=None: {"id": "srv1", "name": "vm", "status": "ACTIVE", "project_id": "proj-1"})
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


# ── extend and backup ───────────────────────────────────────────────────────────

@pytest.mark.parametrize("route", ["extend", "action_extend"])
def test_extending_an_encrypted_volume_casts_only_the_key_id(enc, route):
    svc, db, casts, calls, _ = enc
    _encrypted_volume(svc, db)
    if route == "extend":
        out = svc.extend_volume("secret", {"new_size": 10}, USER, db)
    else:
        out = svc.volume_action("secret", {"os-extend_volume": {"new_size": 10}}, USER, db)
    method, payload = casts[-1]
    assert method == "extend_volume" and payload["new_size_gb"] == 10 and payload["encryption_key_id"] == KEY
    assert out["status"] == "extending" and "encryption_key_id" not in out


def test_extending_a_plain_volume_sends_no_key(enc):
    svc, db, casts, calls, _ = enc
    svc.extend_volume("src", {"new_size": 10}, USER, db)
    assert "encryption_key_id" not in casts[-1][1]


def test_an_attached_encrypted_volume_still_cannot_be_extended(enc):
    svc, db, casts, calls, _ = enc
    _encrypted_volume(svc, db, status="in-use")
    with pytest.raises(HTTPException) as e:
        svc.extend_volume("secret", {"new_size": 10}, USER, db)
    assert e.value.status_code == 409 and casts == []


def _backup(svc, db, name="secret"):
    out = svc.backup_volume(name, svc.BackupIn(name="b1"), USER, db)
    row = db.get(svc.VolumeBackup, out["id"])
    row.status = "available"
    db.commit()
    return out


def test_a_backup_of_an_encrypted_volume_keeps_the_key_id_and_does_not_show_it(enc):
    svc, db, casts, calls, _ = enc
    _encrypted_volume(svc, db)
    out = _backup(svc, db)
    assert db.get(svc.VolumeBackup, out["id"]).encryption_key_id == KEY
    assert out["encrypted"] is True and "encryption_key_id" not in out
    assert casts[-1][0] == "backup_volume" and "encryption_key_id" not in casts[-1][1]
    listed = svc.list_backups(USER, db)["items"]
    assert listed[0]["encrypted"] is True and "encryption_key_id" not in listed[0]
    assert "encryption_key_id" not in svc.show_backup(out["id"], USER, db)


def test_a_backup_of_a_plain_volume_is_not_encrypted(enc):
    svc, db, casts, calls, _ = enc
    out = svc.backup_volume("src", svc.BackupIn(name="b"), USER, db)
    assert out["encrypted"] is False


def test_a_backup_of_an_encrypted_nfs_volume_keeps_the_key(enc):
    svc, db, casts, calls, _ = enc
    db.add(svc.Volume(id="n1", name="nfsenc", size_gb=5, status="available", path="/srv/n1.qcow2", backend="nfs",
                      project_id="proj-1", encryption_key_id=KEY))
    db.commit()
    out = svc.backup_volume("nfsenc", svc.BackupIn(name="b"), USER, db)
    assert out["encrypted"] is True and db.get(svc.VolumeBackup, out["id"]).encryption_key_id == KEY
    assert casts[-1][0] == "backup_volume" and casts[-1][1]["backend"] == "nfs"


def test_a_backup_keeps_the_key_after_its_volume_is_deleted_and_gives_it_back_with_the_last_backup(enc):
    svc, db, casts, calls, _ = enc
    _encrypted_volume(svc, db)
    out = _backup(svc, db)
    svc.delete_volume("secret", USER, db)
    assert calls["delete"] == []                      # the backup still needs the key to be of any use
    db.delete(db.get(svc.Volume, "e1"))               # the conductor removes the row once the worker has deleted the volume
    db.commit()
    svc.delete_backup(out["id"], USER, db)
    assert calls["delete"] == [KEY]


def test_deleting_a_backup_keeps_a_key_that_a_volume_still_uses(enc):
    svc, db, casts, calls, _ = enc
    _encrypted_volume(svc, db)
    out = _backup(svc, db)
    svc.delete_backup(out["id"], USER, db)
    assert calls["delete"] == []


def test_restoring_a_backup_of_an_encrypted_volume_makes_an_encrypted_volume_with_the_same_key(enc):
    svc, db, casts, calls, _ = enc
    _encrypted_volume(svc, db)
    out = _backup(svc, db)
    restored = svc.restore_backup(out["id"], svc.RestoreIn(name="back"), USER, db)
    assert db.get(svc.Volume, restored["id"]).encryption_key_id == KEY
    assert restored["encrypted"] is True and "encryption_key_id" not in restored
    method, payload = casts[-1]
    assert method == "restore_backup" and payload["encrypted"] is True and "encryption_key_id" not in payload


# ── volumes of an encrypted image ─────────────────────────────────────────────

@pytest.fixture
def enc_image(image_ok, monkeypatch):
    svc, db, casts, calls, keys = image_ok
    calls["copy"] = []
    monkeypatch.setattr(keys, "copy", lambda key_id, project_id, name: calls["copy"].append((key_id, project_id, name)) or "key-copy")
    return image_ok


def test_a_volume_of_an_encrypted_image_is_encrypted_with_its_own_copy_of_the_key(enc_image):
    svc, db, casts, calls, _ = enc_image

    out = svc.create_volume(svc.VolumeIn(name="from-enc", size_gb=5, image="enc-img"), USER, db)

    assert calls["copy"] == [("key-img", "proj-1", "volume-from-enc")] and calls["create"] == []
    assert db.get(svc.Volume, out["id"]).encryption_key_id == "key-copy" and out["encrypted"] is True
    payload = casts[-1][1]
    assert payload["encryption_key_id"] == "key-copy" and payload["image_encrypted"] is True


def test_asking_for_encryption_with_an_encrypted_image_still_uses_the_image_key(enc_image):
    svc, db, casts, calls, _ = enc_image

    svc.create_volume(svc.VolumeIn(name="from-enc", size_gb=5, image="enc-img", encrypted=True), USER, db)

    assert calls["create"] == [] and casts[-1][1]["encryption_key_id"] == "key-copy"


def test_a_root_volume_of_an_encrypted_image_is_encrypted(enc_image):
    svc, db, casts, calls, _ = enc_image

    out = svc.create_volume_internal(svc.VolumeInternalIn(name="vm-root-1", size_gb=5, image_ref="img-enc", bootable=True,
                                                          project_id="proj-1", image_encryption_key_id="key-img"), db)

    assert calls["copy"] == [("key-img", "proj-1", "volume-vm-root-1")]
    assert db.get(svc.Volume, out["id"]).encryption_key_id == "key-copy" and casts[-1][1]["image_encrypted"] is True


def test_a_plain_image_gives_a_plain_volume(image_ok):
    svc, db, casts, calls, _ = image_ok

    out = svc.create_volume(svc.VolumeIn(name="plain-img", size_gb=5, image="cirros"), USER, db)

    assert db.get(svc.Volume, out["id"]).encryption_key_id is None and "image_encrypted" not in casts[-1][1]


def test_a_key_copy_that_fails_leaves_no_volume(enc_image, monkeypatch):
    svc, db, casts, calls, keys = enc_image

    def down(key_id, project_id, name):
        raise HTTPException(status_code=502, detail="key-manager unreachable")

    monkeypatch.setattr(keys, "copy", down)
    with pytest.raises(HTTPException) as e:
        svc.create_volume(svc.VolumeIn(name="from-enc", size_gb=5, image="enc-img"), USER, db)
    assert e.value.status_code == 502 and svc.get_volume(db, "from-enc") is None and casts == []


def test_a_failed_cast_gives_the_key_copy_back(enc_image, monkeypatch):
    svc, db, casts, calls, _ = enc_image
    monkeypatch.setattr(svc.clients, "cast_to_worker", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("rabbit down")))

    with pytest.raises(RuntimeError):
        svc.create_volume(svc.VolumeIn(name="from-enc", size_gb=5, image="enc-img"), USER, db)
    assert calls["delete"] == ["key-copy"]
