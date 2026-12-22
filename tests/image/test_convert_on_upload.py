"""Image conversion runs in the background: image-api keeps the upload, marks the image `converting` and casts the work to
image-worker, which reports back on an internal route. Images already stored are converted with POST /images/{ref}/convert."""
import hashlib
import importlib
import io
import json

import pytest
from fastapi.testclient import TestClient

from shared.internal import internal_headers

OWNER = {"project_id": "p1", "role": "member", "sub": "u-owner"}
OTHER = {"project_id": "p2", "role": "member", "sub": "u-other"}
ADMIN = {"project_id": "admin", "role": "admin", "sub": "u-admin"}
INTERNAL = {"sub": "internal", "username": "admin", "project_id": "admin", "project_name": "admin", "role": "admin",
            "roles": ["admin"], "scope_type": "system", "jti": "internal"}


@pytest.fixture
def img(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'i.sqlite'}")
    monkeypatch.setenv("IMAGE_STORE_PATH", str(tmp_path / "store"))
    monkeypatch.setenv("INTERNAL_TOKEN", "internal-test-token")
    import services.image.app.main as m

    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    from shared.auth_middleware import require_auth, require_user_or_internal

    who: dict = dict(OWNER)
    for dep in (require_auth, require_user_or_internal):
        m.app.dependency_overrides[dep] = lambda: who
    m.as_ = lambda identity: (who.clear(), who.update(identity))
    m.client = TestClient(m.app)
    m.info = {"format": "qcow2", "virtual-size": 1048576}
    m.casts = []
    m.cast_fails = False

    class Result:
        def __init__(self, code=0, out="", err=""):
            self.returncode, self.stdout, self.stderr = code, out, err

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["qemu-img", "info"]:
            return Result(out=json.dumps(m.info))
        raise AssertionError(f"image-api runs no {cmd}: the worker converts")

    class Rpc:
        def cast(self, queue, method, args):
            if m.cast_fails:
                raise ConnectionError("rabbit down")
            m.casts.append((queue, method, args))

    monkeypatch.setattr(m.proc, "run", fake_run)
    monkeypatch.setattr(m, "_get_rpc", lambda: Rpc())
    m.deleted_keys = []
    monkeypatch.setattr(m.key_client, "delete_key", lambda key_id: m.deleted_keys.append(key_id) or True)
    return m


QCOW2 = b"QFI\xfb".ljust(100, b"\0") + b"-not-really"   # a header that names no other file


def upload(m, name="i1", disk_format="qcow2", convert_to=None, data=QCOW2, **extra):
    form = {"name": name, "disk_format": disk_format, **extra}
    if convert_to:
        form["convert_to"] = convert_to
    return m.client.post("/images", data=form, files={"file": ("f.qcow2", io.BytesIO(data))})


def row(m, ref="i1"):
    with m.SessionLocal() as db:
        return m.get_image(db, ref)


def props(m, ref="i1"):
    return json.loads(row(m, ref).properties or "{}")


def report(m, image_id, body):
    return m.client.post(f"/internal/images/{image_id}/conversion", json=body, headers=internal_headers())


# ── upload with convert_to ────────────────────────────────────────────────────

def test_an_upload_with_convert_to_is_kept_as_uploaded_and_handed_to_the_worker(img):
    r = upload(img, convert_to="raw")

    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "converting" and body["disk_format"] == "qcow2"
    assert body["checksum"] == hashlib.sha256(QCOW2).hexdigest()
    assert "conversion_started_at" in body["properties"]
    assert img.casts == [("image", "convert_image", {"image_id": body["id"], "disk_format": "raw"})]


@pytest.mark.parametrize("fmt", ["raw", "qcow2", "vmdk", "vdi", "vhd"])
def test_every_supported_format_is_a_valid_target(img, fmt):
    img.info = {"format": "vpc", "virtual-size": 5} if fmt == "qcow2" else img.info
    r = upload(img, disk_format="vhd" if fmt == "qcow2" else "qcow2", convert_to=fmt)

    assert r.status_code == 201, r.text
    assert img.casts[0][2]["disk_format"] == fmt


def test_a_target_outside_the_list_is_refused_and_nothing_is_stored(img):
    r = upload(img, convert_to="iso")

    assert r.status_code == 400 and "raw, qcow2, vmdk, vdi, vhd" in r.json()["detail"]
    assert img.client.get("/images/i1").status_code == 404
    assert not img.IMAGE_STORE_PATH.exists() or list(img.IMAGE_STORE_PATH.iterdir()) == []


def test_an_upload_already_in_the_target_format_is_active_at_once(img):
    r = upload(img, convert_to="qcow2")

    assert r.json()["status"] == "ACTIVE" and img.casts == []


def test_without_convert_to_nothing_is_cast(img):
    assert upload(img).json()["status"] == "ACTIVE" and img.casts == []


def test_when_the_worker_cannot_be_reached_the_image_stays_active_and_says_why(img):
    img.cast_fails = True

    r = upload(img, convert_to="raw")

    assert r.status_code == 201
    assert r.json()["status"] == "ACTIVE" and r.json()["disk_format"] == "qcow2"
    assert "not reached" in r.json()["properties"]["conversion_error"]


def test_convert_to_works_on_the_minio_backend_too(img, monkeypatch):
    class FakeMinio:
        name = "minio"

        def save_image(self, file, object_name):
            data = file.read()
            return len(data), hashlib.sha256(data).hexdigest()

        def delete_image(self, object_name):
            pass

    monkeypatch.setattr(img, "storage_backend", lambda: FakeMinio())

    r = upload(img, convert_to="raw")

    assert r.status_code == 201, r.text
    assert r.json()["status"] == "converting" and r.json()["storage_backend"] == "minio"


def test_import_from_path_converts_in_the_background_and_never_touches_the_source(img, tmp_path):
    source = tmp_path / "src.qcow2"
    source.write_bytes(b"QFI-not-really")

    r = img.client.post("/images/import-path", json={"name": "imp", "path": str(source), "disk_format": "qcow2", "convert_to": "raw"},
                        headers=internal_headers())

    assert r.status_code == 201, r.text
    assert r.json()["status"] == "converting"
    assert img.casts[0][1:] == ("convert_image", {"image_id": r.json()["id"], "disk_format": "raw"})
    assert source.read_bytes() == b"QFI-not-really"


# ── converting an image that is stored ────────────────────────────────────────

def test_the_owner_converts_a_stored_image(img):
    image = upload(img).json()

    r = img.client.post("/images/i1/convert", json={"disk_format": "raw"})

    assert r.status_code == 202, r.text
    assert r.json()["status"] == "converting"
    assert img.casts == [("image", "convert_image", {"image_id": image["id"], "disk_format": "raw"})]


def test_another_project_cannot_convert_an_image_it_can_read(img):
    upload(img, visibility="public")
    img.as_(OTHER)

    assert img.client.post("/images/i1/convert", json={"disk_format": "raw"}).status_code == 403
    assert img.casts == []


@pytest.mark.parametrize("setup, body, status, words", [
    (lambda m: None, {"disk_format": "iso"}, 400, "raw, qcow2, vmdk, vdi, vhd"),
    (lambda m: None, {"disk_format": "qcow2"}, 409, "already qcow2"),
    (lambda m: m.client.patch("/images/i1", json={"protected": True}), {"disk_format": "raw"}, 409, "protected"),
    (lambda m: m.client.post("/images/i1/deactivate"), {"disk_format": "raw"}, 409, "deactivated"),
])
def test_conversions_that_cannot_run_are_refused(img, setup, body, status, words):
    upload(img)
    setup(img)

    r = img.client.post("/images/i1/convert", json=body)

    assert r.status_code == status and words in r.json()["detail"]
    assert img.casts == []


def test_a_second_conversion_while_one_runs_is_refused(img):
    upload(img, convert_to="raw")

    r = img.client.post("/images/i1/convert", json={"disk_format": "vmdk"})

    assert r.status_code == 409 and "converting" in r.json()["detail"]


def test_a_convert_the_worker_cannot_get_is_a_503_and_changes_nothing(img):
    upload(img)
    img.cast_fails = True

    r = img.client.post("/images/i1/convert", json={"disk_format": "raw"})

    assert r.status_code == 503
    assert row(img).status == "ACTIVE" and "conversion_started_at" not in props(img)


def test_an_image_being_converted_cannot_be_deleted(img):
    upload(img, convert_to="raw")

    r = img.client.delete("/images/i1")

    assert r.status_code == 409 and "converted" in r.json()["detail"]


# ── what the worker reports ───────────────────────────────────────────────────

def test_a_finished_conversion_swaps_the_object_and_updates_the_record(img):
    image = upload(img, convert_to="raw").json()
    img.as_(OWNER)
    img.client.post("/images/i1/sign")
    old = img.IMAGE_STORE_PATH / image["object_name"]
    new_name = f"{image['id']}-ab12cd34.raw"
    (img.IMAGE_STORE_PATH / new_name).write_bytes(b"R" * 64)

    r = report(img, image["id"], {"object_name": new_name, "disk_format": "raw", "size": 64, "checksum": "c" * 64,
                                  "os_hash_value": "d" * 128, "virtual_size": 64})

    assert r.status_code == 200, r.text
    image = row(img)
    assert (image.status, image.disk_format, image.size, image.checksum) == ("ACTIVE", "raw", 64, "c" * 64)
    assert (image.os_hash_algo, image.os_hash_value, image.virtual_size) == ("sha512", "d" * 128, 64)
    assert image.object_name == new_name and image.filename == str(img.IMAGE_STORE_PATH / new_name)
    assert image.signature is None   # signed bytes are gone
    assert not old.exists()
    assert "conversion_started_at" not in props(img) and "conversion_error" not in props(img)


def test_a_failed_conversion_leaves_the_image_as_it_was_with_the_reason(img):
    image = upload(img, convert_to="raw").json()

    r = report(img, image["id"], {"error": "qemu-img: broken"})

    assert r.status_code == 200
    assert row(img).status == "ACTIVE" and row(img).disk_format == "qcow2" and row(img).object_name == image["object_name"]
    assert props(img)["conversion_error"] == "qemu-img: broken"
    assert (img.IMAGE_STORE_PATH / image["object_name"]).exists()


def test_a_report_for_an_image_that_is_not_converting_is_a_409(img):
    image = upload(img).json()

    r = report(img, image["id"], {"object_name": f"{image['id']}-x.raw", "disk_format": "raw", "size": 1, "checksum": "c",
                                  "os_hash_value": "d", "virtual_size": 1})

    assert r.status_code == 409
    assert row(img).disk_format == "qcow2"


def test_a_report_for_a_deleted_image_is_a_404(img):
    assert report(img, "gone", {"error": "x"}).status_code == 404


def test_a_report_must_name_an_object_of_the_image(img):
    image = upload(img, convert_to="raw").json()

    r = report(img, image["id"], {"object_name": "someone-else.raw", "disk_format": "raw", "size": 1, "checksum": "c",
                                  "os_hash_value": "d", "virtual_size": 1})

    assert r.status_code == 400
    assert row(img).status == "converting"


def test_only_the_internal_token_reports(img):
    image = upload(img, convert_to="raw").json()

    r = img.client.post(f"/internal/images/{image['id']}/conversion", json={"error": "x"})

    assert r.status_code in (401, 403)


# ── encrypted images ──────────────────────────────────────────────────────────

def upload_encrypted(m, name="enc", key="key-img-1"):
    m.as_(INTERNAL)
    m.info = {"format": "luks", "virtual-size": 1048576, "encrypted": True}
    r = upload(m, name=name, disk_format="raw", encryption_key_id=key, project_id="p1")
    m.as_(OWNER)
    return r


def test_the_internal_upload_of_an_encrypted_volume_records_its_key(img):
    r = upload_encrypted(img)

    assert r.status_code == 201, r.text
    body = r.json()
    assert body["disk_format"] == "raw" and body["project_id"] == "p1"
    assert body["properties"]["cinder_encryption_key_id"] == "key-img-1"
    assert body["properties"]["cinder_encryption_key_deletion_policy"] == "on_image_deletion"


def test_an_encrypted_upload_must_hold_a_luks_container(img):
    img.as_(INTERNAL)

    r = upload(img, name="enc", disk_format="raw", encryption_key_id="k", project_id="p1")   # qemu-img says qcow2

    assert r.status_code == 400 and "LUKS" in r.json()["detail"]


def test_a_user_cannot_name_a_key_for_an_upload(img):
    r = upload(img, disk_format="raw", encryption_key_id="someone-elses-key")

    assert r.status_code == 403
    assert img.client.get("/images/i1").status_code == 404


@pytest.mark.parametrize("who", [OWNER, ADMIN])
def test_nobody_sets_the_key_of_an_image_through_patch(img, who):
    upload(img)
    img.as_(who)

    for key in ("cinder_encryption_key_id", "cinder_encryption_key_deletion_policy"):
        r = img.client.patch("/images/i1", json={"properties": {key: "victim-key"}})
        assert r.status_code == 403, key
    assert "cinder_encryption_key_id" not in props(img)


def test_an_encrypted_image_cannot_be_converted(img):
    upload_encrypted(img)

    r = img.client.post("/images/enc/convert", json={"disk_format": "qcow2"})

    assert r.status_code == 409 and "encrypted" in r.json()["detail"]


def test_deleting_an_encrypted_image_deletes_its_copy_of_the_key(img):
    upload_encrypted(img)

    assert img.client.delete("/images/enc").status_code == 200
    assert img.deleted_keys == ["key-img-1"]


def test_deleting_a_plain_image_touches_no_key(img):
    upload(img)

    img.client.delete("/images/i1")

    assert img.deleted_keys == []
