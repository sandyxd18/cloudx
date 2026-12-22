"""convert_to=raw: the stored file of an image is replaced by its raw conversion at upload, so a boot does not convert it again."""
import hashlib
import importlib
import io

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def img(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'i.sqlite'}")
    monkeypatch.setenv("IMAGE_STORE_PATH", str(tmp_path / "store"))
    monkeypatch.setenv("IMAGE_CONVERT_DIR", str(tmp_path / "work"))
    import services.image.app.main as m

    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    from shared.auth_middleware import require_auth, require_user_or_internal

    for dep in (require_auth, require_user_or_internal):
        m.app.dependency_overrides[dep] = lambda: {"project_id": "p1", "role": "admin"}
    m.client = TestClient(m.app)
    m.qemu_calls = []
    m.convert_fails = False

    class Result:
        def __init__(self, code=0, out="", err=""):
            self.returncode, self.stdout, self.stderr = code, out, err

    def fake_run(cmd, **kwargs):
        m.qemu_calls.append(cmd)
        if cmd[:2] == ["qemu-img", "info"]:
            return Result(out='{"format": "qcow2", "virtual-size": 1048576}')
        if cmd[:2] == ["qemu-img", "convert"]:
            if m.convert_fails:
                return Result(1, err="convert broke")
            open(cmd[-1], "wb").write(b"R" * 1048576)  # the raw file: as big as the virtual size
            return Result()
        raise AssertionError(cmd)

    monkeypatch.setattr(m.proc, "run", fake_run)
    return m


QCOW2 = b"QFI\xfb".ljust(100, b"\0") + b"-not-really"   # a header that names no other file


def upload(m, name="i1", disk_format="qcow2", convert_to=None, data=QCOW2):
    form = {"name": name, "disk_format": disk_format}
    if convert_to:
        form["convert_to"] = convert_to
    return m.client.post("/images", data=form, files={"file": ("f.qcow2", io.BytesIO(data))})


def test_a_qcow2_upload_with_convert_to_raw_is_stored_as_raw_with_new_size_and_hashes(img):
    r = upload(img, convert_to="raw")

    assert r.status_code == 201, r.text
    body = r.json()
    assert body["disk_format"] == "raw" and body["status"] == "ACTIVE"
    assert body["size"] == 1048576 and body["virtual_size"] == 1048576
    raw = b"R" * 1048576
    assert body["checksum"] == hashlib.sha256(raw).hexdigest()
    assert body["os_hash_value"] == hashlib.sha512(raw).hexdigest()
    stored = img.IMAGE_STORE_PATH / body["object_name"] if "object_name" in body else next(img.IMAGE_STORE_PATH.iterdir())
    assert stored.read_bytes() == raw
    convert = [c for c in img.qemu_calls if c[1] == "convert"][0]
    assert convert[:6] == ["qemu-img", "convert", "-f", "qcow2", "-O", "raw"]
    assert list(img.IMAGE_STORE_PATH.glob("*.tmp")) == []   # no half-written file is left


def test_qemu_img_writes_on_local_disk_and_the_store_gets_a_plain_copy(img):
    """qemu-img leaves holes in a raw file, and a CephFS store read the data next to them back as zeros once the page
    cache was dropped (lab, 2026-12-17): the store only ever gets a file written byte by byte."""
    body = upload(img, convert_to="raw").json()

    convert = [c for c in img.qemu_calls if c[1] == "convert"][0]
    assert convert[-1].startswith(str(img.CONVERT_DIR) + "/")
    assert next(img.IMAGE_STORE_PATH.iterdir()).read_bytes() == b"R" * 1048576
    assert body["size"] == 1048576
    assert list(img.CONVERT_DIR.iterdir()) == []


def test_a_failed_copy_into_the_store_is_a_502_and_leaves_nothing(img, monkeypatch):
    def full(*a, **kw):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(img.shutil, "copyfileobj", full)

    r = upload(img, convert_to="raw")

    assert r.status_code == 502 and "No space left" in r.json()["detail"]
    assert img.client.get("/images/i1").status_code == 404
    assert list(img.IMAGE_STORE_PATH.iterdir()) == [] and list(img.CONVERT_DIR.iterdir()) == []


def test_without_convert_to_the_file_stays_as_uploaded(img):
    body = upload(img).json()

    assert body["disk_format"] == "qcow2"
    assert not [c for c in img.qemu_calls if c[1] == "convert"]


def test_an_image_that_is_already_raw_is_not_converted(img):
    img.proc.run = lambda cmd, **k: type("R", (), {"returncode": 0, "stdout": '{"format": "raw", "virtual-size": 5}', "stderr": ""})()

    body = upload(img, disk_format="raw", convert_to="raw", data=b"hello").json()

    assert body["disk_format"] == "raw" and body["size"] == 5


def test_a_target_other_than_raw_is_refused_and_nothing_is_stored(img):
    r = upload(img, convert_to="vmdk")

    assert r.status_code == 400 and "raw" in r.json()["detail"]
    assert img.client.get("/images/i1").status_code == 404
    assert list(img.IMAGE_STORE_PATH.iterdir()) == []


def test_a_failed_conversion_removes_the_upload(img):
    img.convert_fails = True

    r = upload(img, convert_to="raw")

    assert r.status_code == 502 and "convert broke" in r.json()["detail"]
    assert img.client.get("/images/i1").status_code == 404
    assert list(img.IMAGE_STORE_PATH.iterdir()) == []


def test_convert_to_is_refused_on_the_minio_backend(img, monkeypatch):
    monkeypatch.setattr(img, "IMAGE_STORAGE_BACKEND", "minio")

    r = upload(img, convert_to="raw")

    assert r.status_code == 400 and "file backend" in r.json()["detail"]


def test_import_from_path_can_convert_too(img, tmp_path):
    source = tmp_path / "src.qcow2"
    source.write_bytes(b"QFI-not-really")
    from shared.internal import internal_headers

    r = img.client.post("/images/import-path", json={"name": "imp", "path": str(source), "disk_format": "qcow2", "convert_to": "raw"},
                        headers=internal_headers())

    assert r.status_code == 201, r.text
    assert r.json()["disk_format"] == "raw" and r.json()["size"] == 1048576
    assert source.read_bytes() == b"QFI-not-really"   # the file the operator pointed at is never touched
