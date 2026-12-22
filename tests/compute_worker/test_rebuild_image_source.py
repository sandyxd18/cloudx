"""Rebuild and rescue: the worker runs as root, so an image must not name another file of the node."""
import shutil
import subprocess

import pytest
from services.compute_worker.app import image_manager as im

pytestmark = pytest.mark.skipif(not shutil.which("qemu-img"), reason="needs qemu-img")


@pytest.fixture
def prepare(monkeypatch, tmp_path):
    def run(image):
        monkeypatch.setattr(im, "fetch_image_meta", lambda ref: {"id": "i"})
        monkeypatch.setattr(im, "download_image", lambda meta: image)
        if hasattr(im, "image_trust"):
            monkeypatch.setattr(im.image_trust, "check", lambda *a: None)
        return im.download_and_prepare_disk("i", tmp_path / "server" / "disk.qcow2")
    return run


def test_an_image_with_a_backing_file_is_refused(prepare, tmp_path):
    other, image = tmp_path / "other", tmp_path / "image"
    other.write_bytes(b"of the host" * 6000)
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw", "-b", str(other), str(image)], check=True)
    with pytest.raises(RuntimeError, match="another file"):
        prepare(image)
    assert not (tmp_path / "server" / "disk.qcow2").exists()


def test_a_whole_image_becomes_the_disk(prepare, tmp_path):
    raw, image = tmp_path / "raw", tmp_path / "image"
    raw.write_bytes(b"data" * 16384)
    subprocess.run(["qemu-img", "convert", "-f", "raw", "-O", "vmdk", str(raw), str(image)], check=True)
    disk = prepare(image)
    subprocess.run(["qemu-img", "convert", "-f", "qcow2", "-O", "raw", str(disk), str(tmp_path / "back")], check=True)
    assert (tmp_path / "back").read_bytes() == raw.read_bytes()
