"""Importing an image from a URL: not from inside the cloud, and only an image that is one whole file."""
import contextlib
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from services.image_worker.app import main as worker
from shared import catalog

needs_qemu = pytest.mark.skipif(not shutil.which("qemu-img"), reason="needs qemu-img")


@pytest.fixture
def store(monkeypatch, tmp_path):
    """The worker with image-api replaced: `tasks` and `images` are what it reported, `serve(body)` what the source sends."""
    out = SimpleNamespace(path=tmp_path / "store", tasks=[], images=[], asked=[])
    monkeypatch.setattr(worker, "IMAGE_STORE_PATH", out.path)
    monkeypatch.setattr(worker, "IMAGE_STORAGE_BACKEND", "file")
    monkeypatch.setattr(catalog, "url", lambda *a, **kw: "http://image-api/")
    monkeypatch.setattr(worker, "_patch_task", lambda i, body: out.tasks.append(body))
    monkeypatch.setattr(worker, "_patch_image", lambda i, body: out.images.append(body))

    def serve(body, status=200):
        def send(method, url, **kw):
            out.asked.append((method, url, kw["redirects"] > 0))
            return contextlib.nullcontext(SimpleNamespace(status_code=status, iter_content=lambda n: iter([body])))
        monkeypatch.setattr(worker.outbound, "send", send)
    out.serve = serve
    out.run = lambda url="http://src.test/x.qcow2": worker.handle_import_image_task(
        {"task_id": "t", "image_id": "i", "import_from": url, "image_properties": {"disk_format": "qcow2"}})
    return out


@needs_qemu
def test_an_image_is_imported(store, tmp_path):
    f = tmp_path / "image"
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(f), "1M"], check=True)
    store.serve(f.read_bytes())
    store.run()
    assert store.tasks[-1]["status"] == "success" and store.images[-1]["status"] == "ACTIVE"
    assert [(p.name, p.read_bytes()) for p in store.path.iterdir()] == [("i.qcow2", f.read_bytes())]
    assert store.asked == [("GET", "http://src.test/x.qcow2", True)]


def test_a_source_inside_the_cloud_is_refused(store):
    store.run("http://127.0.0.1:8005/internal")
    assert store.tasks[-1]["status"] == "failure" and "non-public" in store.tasks[-1]["message"]
    assert store.images == [{"status": "error"}]


@needs_qemu
def test_an_image_that_takes_data_from_another_file_is_refused(store, tmp_path):
    f, other = tmp_path / "image", tmp_path / "other"
    other.write_bytes(b"x" * 65536)
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw", "-b", str(other), str(f)], check=True)
    store.serve(f.read_bytes())
    store.run()
    assert store.tasks[-1]["status"] == "failure" and "another file" in store.tasks[-1]["message"]
    assert store.images == [{"status": "error"}]
    assert list(store.path.iterdir()) == []


def test_an_error_of_the_source_is_reported(store):
    store.serve(b"gone", 404)
    store.run()
    assert store.tasks[-1]["status"] == "failure" and "404" in store.tasks[-1]["message"]
    assert "gone" not in store.tasks[-1]["message"]
