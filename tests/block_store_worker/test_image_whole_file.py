"""A volume from an image: a VMDK that names its extents must not bring a file of the storage node into the volume."""
import shutil

import pytest
from services.block_store_worker.app import images

pytestmark = pytest.mark.skipif(not shutil.which("qemu-img"), reason="needs qemu-img")


def test_a_vmdk_that_names_its_extents_is_refused(tmp_path):
    other, vmdk = tmp_path / "other", tmp_path / "a.vmdk"
    other.write_bytes(b"x" * 65536)
    vmdk.write_text(f'# Disk DescriptorFile\nversion=1\nCID=fffffffe\nparentCID=ffffffff\ncreateType="monolithicFlat"\nRW 128 FLAT "{other}" 0\n')
    with pytest.raises(RuntimeError, match="another file"):
        images.inspect(str(vmdk))
