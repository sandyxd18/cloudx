"""An upload that takes its data from another file is refused."""
import shutil
import subprocess

import pytest
from fastapi import HTTPException
from services.image.app import main as api

pytestmark = pytest.mark.skipif(not shutil.which("qemu-img"), reason="needs qemu-img")


def test_backing_file_and_vmdk_extents_are_refused(tmp_path):
    other, qcow, vmdk = tmp_path / "other", tmp_path / "a.qcow2", tmp_path / "a.vmdk"
    other.write_bytes(b"x" * 65536)
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw", "-b", str(other), str(qcow)], check=True)
    vmdk.write_text(f'# Disk DescriptorFile\nversion=1\nCID=fffffffe\nparentCID=ffffffff\ncreateType="monolithicFlat"\nRW 128 FLAT "{other}" 0\n')
    for path, fmt in ((qcow, "qcow2"), (vmdk, "vmdk")):
        with pytest.raises(HTTPException) as e:
            api._inspect(path, fmt)
        assert e.value.status_code == 400 and "another file" in e.value.detail


def test_a_whole_image_passes(tmp_path):
    f = tmp_path / "a.qcow2"
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(f), "1M"], check=True)
    assert api._inspect(f, "qcow2") == 1 << 20
