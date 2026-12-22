"""A volume from an image: the worker runs as root, so an image must not bring a file of the node into the volume."""
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from services.block_store_worker.app import main as worker

pytestmark = pytest.mark.skipif(not shutil.which("qemu-img"), reason="needs qemu-img")


@pytest.fixture
def download(monkeypatch, tmp_path):
    monkeypatch.setattr(worker.tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()

    def run(image):
        class Reply(SimpleNamespace):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass
        reply = Reply(raise_for_status=lambda: None, json=lambda: {"id": "i"}, iter_content=lambda chunk_size: iter([image.read_bytes()]))
        monkeypatch.setattr(worker.requests, "get", lambda *a, **kw: reply)
        return worker.download_image("i", "http://image")[0]
    return run


def test_an_image_that_names_another_file_is_refused_and_not_kept(download, tmp_path):
    other, qcow, vmdk = tmp_path / "other", tmp_path / "a.qcow2", tmp_path / "a.vmdk"
    other.write_bytes(b"x" * 65536)
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw", "-b", str(other), str(qcow)], check=True)
    vmdk.write_text(f'# Disk DescriptorFile\nversion=1\nCID=fffffffe\nparentCID=ffffffff\ncreateType="monolithicFlat"\nRW 128 FLAT "{other}" 0\n')
    for image in (qcow, vmdk):
        with pytest.raises(RuntimeError, match="another file"):
            download(image)
    assert list((tmp_path / "tmp").iterdir()) == []


def test_a_whole_image_is_downloaded(download, tmp_path):
    f = tmp_path / "a.qcow2"
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(f), "1M"], check=True)
    assert open(download(f), "rb").read() == f.read_bytes()
