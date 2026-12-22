"""An image file that takes data from another file is refused: qemu-img, run by a service, would copy that file into the image."""
import shutil
import struct
import subprocess

import pytest
from shared import disk_image

needs_qemu = pytest.mark.skipif(not shutil.which("qemu-img"), reason="needs qemu-img")


def qemu_img(*args):
    subprocess.run(["qemu-img", *map(str, args)], check=True, capture_output=True)


@pytest.fixture
def host_file(tmp_path):
    f = tmp_path / "host-file"
    f.write_bytes(b"of the host".ljust(65536, b"."))
    return f


def descriptor(host_file, before=""):
    return f'{before}version=1\nCID=fffffffe\nparentCID=ffffffff\ncreateType="monolithicFlat"\nRW 128 FLAT "{host_file}" 0\n'


@needs_qemu
@pytest.mark.parametrize("fmt", ["raw", "qcow2", "vmdk", "vdi", "vpc"])
def test_a_whole_image_passes_with_its_format(tmp_path, fmt):
    f = tmp_path / "image"
    qemu_img("create", "-f", fmt, f, "1M")
    assert disk_image.check(f)["format"] == fmt


@needs_qemu
def test_a_stream_optimized_vmdk_passes(tmp_path):
    raw, f = tmp_path / "raw", tmp_path / "image"
    raw.write_bytes(b"data" * 65536)
    qemu_img("convert", "-O", "vmdk", "-o", "subformat=streamOptimized", raw, f)
    assert disk_image.check(f)["format"] == "vmdk"


@needs_qemu
def test_a_backing_file_is_refused(tmp_path, host_file):
    f = tmp_path / "image"
    qemu_img("create", "-f", "qcow2", "-F", "raw", "-b", host_file, f)
    with pytest.raises(disk_image.Refused, match="another file"):
        disk_image.check(f)


@needs_qemu
def test_an_external_data_file_is_refused(tmp_path):
    f = tmp_path / "image"
    qemu_img("create", "-f", "qcow2", "-o", f"data_file={tmp_path / 'data'},data_file_raw=on", f, "1M")
    with pytest.raises(disk_image.Refused, match="another file"):
        disk_image.check(f)


@needs_qemu
@pytest.mark.parametrize("before", ["# Disk DescriptorFile\n", "", "# x\n\n  \n"])
def test_a_vmdk_that_names_its_extents_is_refused(tmp_path, host_file, before):
    f = tmp_path / "image"
    f.write_text(descriptor(host_file, before))
    with pytest.raises(disk_image.Refused, match="another file"):
        disk_image.check(f)


@needs_qemu
def test_a_descriptor_inside_a_sparse_vmdk_is_refused(tmp_path, host_file):
    """A sparse header with no capacity makes QEMU read the extents from the descriptor in the file."""
    f = tmp_path / "image"
    header = b"KDMV" + struct.pack("<IIQQQQ", 1, 3, 0, 128, 1, 20)
    f.write_bytes(header.ljust(512, b"\0") + descriptor(host_file, "# Disk DescriptorFile\n").encode().ljust(20 * 512, b"\0"))
    with pytest.raises(disk_image.Refused):
        disk_image.check(f)


@needs_qemu
def test_formats_that_are_not_for_images_are_refused(tmp_path, host_file):
    f = tmp_path / "image"
    qemu_img("create", "-f", "qed", "-F", "raw", "-b", host_file, f)
    with pytest.raises(disk_image.Refused):
        disk_image.check(f)


def test_the_header_alone_is_enough_to_refuse(tmp_path, monkeypatch):
    """qemu-img opens the other file even for `info`, so it does not get to see such an image."""
    monkeypatch.setattr(disk_image, "output", lambda *a, **kw: pytest.fail("qemu-img was run"))
    f = tmp_path / "image"
    f.write_bytes(b"QFI\xfb" + struct.pack(">IQI", 3, 512, 8) + b"\0" * 500)
    with pytest.raises(disk_image.Refused):
        disk_image.check(f)
    f.write_bytes((b"QFI\xfb" + struct.pack(">IQI", 3, 0, 0)).ljust(72, b"\0") + struct.pack(">Q", 4) + b"\0" * 500)
    with pytest.raises(disk_image.Refused):
        disk_image.check(f)


def test_an_empty_or_short_file_does_not_break_the_header_check(tmp_path):
    f = tmp_path / "image"
    for content in (b"", b"Q", b"QFI\xfb", b"#", b"\n\n"):
        f.write_bytes(content)
        disk_image.check_header(f)


def test_what_qemu_img_reports_is_checked_too():
    for info in ({"format": "qcow2", "backing-filename": "/x"}, {"format": "qcow2", "format-specific": {"data": {"data-file": "/x"}}},
                 {"format": "vmdk", "format-specific": {"data": {"create-type": "monolithicFlat"}}}, {"format": "vmdk"}, {"format": "qed"},
                 {"format": "raw", "children": [{"name": "file"}, {"name": "extents.0"}]}):
        with pytest.raises(disk_image.Refused):
            disk_image.check_info(info)
    disk_image.check_info({"format": "luks", "children": [{"name": "file"}]})
