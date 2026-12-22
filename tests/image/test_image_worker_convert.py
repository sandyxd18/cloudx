"""image-worker's convert_image: qemu-img writes the new format to a new object of the image, the worker reports size and
hashes to image-api, and drops what it made when image-api does not take it. A failure is reported with its reason."""
import hashlib
import json

import pytest
import requests

from services.image_worker.app import convert
from services.image_worker.app import main as worker
from shared import catalog

IMAGE = {"id": "img-1", "status": "converting", "storage_backend": "file", "object_name": "img-1-cirros.qcow2",
         "disk_format": "qcow2"}


class Reply:
    def __init__(self, code, body=None):
        self.status_code, self._body = code, body or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(str(self.status_code))


@pytest.fixture
def w(monkeypatch, tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    (store / IMAGE["object_name"]).write_bytes(b"QFI-source")
    monkeypatch.setattr(convert, "IMAGE_STORE_PATH", store)
    monkeypatch.setattr(convert, "WORK_DIR", tmp_path / "work")
    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": "http://image-api/")
    state = {"record": dict(IMAGE), "reports": [], "report_code": 200, "commands": [], "source_format": "qcow2",
             "fail": None, "store": store, "uploads": [], "s3_deleted": []}

    def get(url, **kw):
        if state["record"] is None:
            return Reply(404)
        return Reply(200, state["record"])

    def post(url, **kw):
        state["reports"].append((url, kw["json"]))
        if isinstance(state["report_code"], Exception):
            raise state["report_code"]
        return Reply(state["report_code"])

    def run(cmd, **kw):
        state["commands"].append(cmd)
        if cmd[:2] == ["qemu-img", "convert"]:
            if state["fail"]:
                open(cmd[-1], "wb").write(b"half")
                raise RuntimeError(state["fail"])
            open(cmd[-1], "wb").write(b"CONVERTED")

    def output(cmd, **kw):
        state["commands"].append(cmd)
        if cmd[-1].endswith(IMAGE["object_name"]) or cmd[-1].endswith(".download"):
            return json.dumps({"format": state["source_format"], "virtual-size": 9, **state.get("extra_info", {})})
        return json.dumps({"format": "raw", "virtual-size": 4096})

    monkeypatch.setattr(convert.requests, "get", get)
    monkeypatch.setattr(convert.requests, "post", post)
    monkeypatch.setattr(convert, "run", run)
    monkeypatch.setattr(convert, "output", output)
    monkeypatch.setattr(convert.disk_image, "output", output)
    return state


def new_files(state):
    return sorted(p.name for p in state["store"].iterdir() if p.name != IMAGE["object_name"])


def test_the_worker_handles_convert_image():
    assert worker.HANDLERS["convert_image"] is convert.handle_convert_image


def test_a_conversion_writes_a_new_object_and_reports_what_it_holds(w):
    convert.handle_convert_image({"image_id": "img-1", "disk_format": "raw"})

    [made] = new_files(w)
    assert made.startswith("img-1-") and made.endswith(".raw")
    qemu = [c for c in w["commands"] if c[:2] == ["qemu-img", "convert"]][0]
    assert qemu[:-1] == ["qemu-img", "convert", "-f", "qcow2", "-O", "raw", str(w["store"] / IMAGE["object_name"])]
    [(url, body)] = w["reports"]
    assert url == "http://image-api/internal/images/img-1/conversion"
    assert body == {"object_name": made, "disk_format": "raw", "size": 9,
                    "checksum": hashlib.sha256(b"CONVERTED").hexdigest(),
                    "os_hash_value": hashlib.sha512(b"CONVERTED").hexdigest(), "virtual_size": 4096}
    assert (w["store"] / IMAGE["object_name"]).read_bytes() == b"QFI-source"   # image-api removes the old one


def test_qemu_img_writes_in_the_work_dir_and_the_store_gets_a_plain_copy(w):
    """qemu-img leaves holes in what it writes (zeros of raw, parts of vhd), and a CephFS store lost the data next to
    them once the page cache was dropped: the store only ever gets a file written byte by byte."""
    convert.handle_convert_image({"image_id": "img-1", "disk_format": "raw"})

    [made] = new_files(w)
    qemu = [c for c in w["commands"] if c[:2] == ["qemu-img", "convert"]][0]
    assert qemu[-1] == str(convert.WORK_DIR / made)
    assert (w["store"] / made).read_bytes() == b"CONVERTED"
    assert list(convert.WORK_DIR.iterdir()) == []


def test_a_failed_copy_into_the_store_is_reported_and_leaves_nothing(w, monkeypatch):
    def full(*a, **kw):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(convert.shutil, "copyfileobj", full)

    convert.handle_convert_image({"image_id": "img-1", "disk_format": "raw"})

    assert new_files(w) == [] and list(convert.WORK_DIR.iterdir()) == []
    assert "No space left" in w["reports"][0][1]["error"]


def test_vhd_is_qemu_imgs_vpc(w):
    convert.handle_convert_image({"image_id": "img-1", "disk_format": "vhd"})

    qemu = [c for c in w["commands"] if c[:2] == ["qemu-img", "convert"]][0]
    assert qemu[4:6] == ["-O", "vpc"]
    assert w["reports"][0][1]["disk_format"] == "vhd"


def test_the_source_format_is_what_qemu_img_finds_not_what_the_record_says(w):
    w["extra_info"] = {"format-specific": {"type": "vmdk", "data": {"create-type": "monolithicSparse"}}}
    w["source_format"] = "vmdk"

    convert.handle_convert_image({"image_id": "img-1", "disk_format": "raw"})

    qemu = [c for c in w["commands"] if c[:2] == ["qemu-img", "convert"]][0]
    assert qemu[2:4] == ["-f", "vmdk"]


def test_a_failed_conversion_reports_the_reason_and_leaves_no_file(w):
    w["fail"] = "qemu-img: Could not open"

    convert.handle_convert_image({"image_id": "img-1", "disk_format": "raw"})

    assert new_files(w) == []
    assert w["reports"][0][1] == {"error": "qemu-img: Could not open"}


@pytest.mark.parametrize("extra, words", [
    ({"backing-filename": "/etc/shadow"}, "another file"),
    ({"format-specific": {"data": {"data-file": "/etc/shadow"}}}, "another file"),
])
def test_an_image_that_reads_another_file_is_not_converted(w, extra, words):
    w["extra_info"] = extra

    convert.handle_convert_image({"image_id": "img-1", "disk_format": "raw"})

    assert not [c for c in w["commands"] if c[:2] == ["qemu-img", "convert"]]
    assert words in w["reports"][0][1]["error"]


def test_a_luks_container_is_not_converted(w):
    w["source_format"] = "luks"

    convert.handle_convert_image({"image_id": "img-1", "disk_format": "qcow2"})

    assert "encrypted" in w["reports"][0][1]["error"]


@pytest.mark.parametrize("code", [404, 409])
def test_an_object_image_api_does_not_take_is_removed(w, code):
    w["report_code"] = code

    convert.handle_convert_image({"image_id": "img-1", "disk_format": "raw"})

    assert new_files(w) == []


def test_an_object_is_removed_when_image_api_cannot_be_reached(w):
    w["report_code"] = requests.ConnectionError("down")

    convert.handle_convert_image({"image_id": "img-1", "disk_format": "raw"})

    assert new_files(w) == []


@pytest.mark.parametrize("record", [None, {**IMAGE, "status": "ACTIVE"}])
def test_an_image_that_is_gone_or_not_converting_is_left_alone(w, record):
    w["record"] = record

    convert.handle_convert_image({"image_id": "img-1", "disk_format": "raw"})

    assert w["commands"] == [] and w["reports"] == []


def test_a_minio_image_is_downloaded_converted_and_uploaded(w, monkeypatch, tmp_path):
    w["record"] = {**IMAGE, "storage_backend": "minio"}

    class S3:
        def download_file(self, bucket, key, path):
            w["uploads"].append(("down", bucket, key))
            open(path, "wb").write(b"QFI-source")

        def upload_file(self, path, bucket, key):
            w["uploads"].append(("up", bucket, key, open(path, "rb").read()))

        def delete_object(self, Bucket, Key):
            w["s3_deleted"].append(Key)

    monkeypatch.setattr(convert, "s3_client", lambda: S3())
    monkeypatch.setattr(convert, "MINIO_BUCKET", "imgs")

    convert.handle_convert_image({"image_id": "img-1", "disk_format": "raw"})

    down, up = w["uploads"]
    assert down == ("down", "imgs", IMAGE["object_name"])
    assert up[:2] == ("up", "imgs") and up[2].startswith("img-1-") and up[3] == b"CONVERTED"
    assert w["reports"][0][1]["object_name"] == up[2]
    assert list((tmp_path / "work").iterdir()) == []   # the downloaded and converted files are gone


def test_a_minio_object_image_api_does_not_take_is_deleted(w, monkeypatch):
    w["record"] = {**IMAGE, "storage_backend": "minio"}
    w["report_code"] = 409

    class S3:
        def download_file(self, bucket, key, path):
            open(path, "wb").write(b"QFI-source")

        def upload_file(self, path, bucket, key):
            w["uploads"].append(key)

        def delete_object(self, Bucket, Key):
            w["s3_deleted"].append(Key)

    monkeypatch.setattr(convert, "s3_client", lambda: S3())

    convert.handle_convert_image({"image_id": "img-1", "disk_format": "raw"})

    assert w["s3_deleted"] == w["uploads"] and len(w["uploads"]) == 1
