"""The config drive is an ISO on a CD-ROM or a vfat image on a disk. The node's setting picks the format of a new server;
after that the server keeps it, whatever the setting of the node that makes the drive again."""
import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from services.compute_worker.app import cloudinit, libvirt_driver, live_migration, worker  # noqa: E402

SERVICES = Path(__file__).resolve().parents[2] / "services"
PORT = {"id": "p1", "mac_address": "02:00:00:00:00:01", "fixed_ip": "10.10.0.5", "cidr": "10.10.0.0/24"}
needs_vfat = pytest.mark.skipif(not (shutil.which("mkfs.vfat") and shutil.which("mcopy")), reason="dosfstools and mtools")


def drive(tmp_path, **kw):
    return cloudinit.create_config_drive(tmp_path, "server-1", "web-3", None, PORT, **kw)


@pytest.mark.parametrize("setting,existing,expected", [
    ("iso9660", None, "iso9660"), ("vfat", None, "vfat"),
    ("vfat", "/i/1/seed.iso", "iso9660"), ("iso9660", "/i/1/seed.vfat", "vfat"),
])
def test_a_server_that_has_a_drive_keeps_its_format(monkeypatch, setting, existing, expected):
    monkeypatch.setattr(cloudinit, "CONFIG_DRIVE_FORMAT", setting)

    assert cloudinit.drive_format(existing) == expected


@needs_vfat
def test_the_vfat_drive_is_labelled_cidata_and_holds_the_three_files(tmp_path):
    image = drive(tmp_path, existing="/i/1/seed.vfat", user_data_content="#cloud-config\n" + "# x\n" * 100_000, launch_index=2)

    assert image == tmp_path / "seed.vfat"
    label = subprocess.run(["mlabel", "-s", "-i", str(image), "::"], capture_output=True, text=True).stdout
    assert "cidata" in label
    for name in ("meta-data", "user-data", "network-config"):
        inside = subprocess.run(["mtype", "-i", str(image), f"::{name}"], capture_output=True, check=True).stdout
        assert inside == (tmp_path / "cloud-init" / name).read_bytes()


@needs_vfat
def test_a_vfat_drive_is_made_again_over_the_old_one(tmp_path):
    drive(tmp_path, existing="seed.vfat", user_data_content="#cloud-config\n# old\n")
    image = drive(tmp_path, existing="seed.vfat", user_data_content="#cloud-config\n# new\n")

    assert subprocess.run(["mtype", "-i", str(image), "::user-data"], capture_output=True).stdout.endswith(b"# new\n")


def test_without_mtools_the_build_says_what_is_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(cloudinit, "tool_available", lambda name: name != "mcopy")

    with pytest.raises(RuntimeError, match="vfat config drive needs mtools"):
        drive(tmp_path, existing="seed.vfat")


def test_the_launch_index_is_in_the_meta_data(tmp_path):
    assert '"launch-index": 2' in cloudinit.render_meta_data("server-1", "web-3", launch_index=2)


def _disks(seed):
    xml = libvirt_driver.domain_xml("vm", 512, 1, "/dev/vg/root", seed, "tap0", "02:00:00:00:00:01")
    return ET.fromstring(xml).findall("./devices/disk")


def test_the_iso_stays_a_cdrom():
    root, seed = _disks("/i/1/seed.iso")

    assert (seed.get("device"), seed.find("target").get("dev"), seed.find("target").get("bus")) == ("cdrom", "hda", "ide")


def test_the_vfat_drive_is_a_read_only_disk_after_the_root_disk():
    root, seed = _disks("/i/1/seed.vfat")

    assert root.find("target").get("dev") == "sda"   # the first disk is the one the guest boots from
    assert seed.get("device") == "disk" and seed.find("readonly") is not None
    assert (seed.find("target").get("dev"), seed.find("target").get("bus")) == ("vda", "virtio")  # QEMU has no read-only IDE disk
    assert seed.find("source").get("file") == "/i/1/seed.vfat" and seed.find("driver").get("type") == "raw"


@pytest.mark.parametrize("action", ["rebuild_server", "rescue_server", "unrescue_server"])
def test_making_the_domain_again_passes_the_drive_the_server_has(tmp_path, monkeypatch, action):
    seen = {}
    seed = tmp_path / "seed.vfat"
    seed.write_bytes(b"")
    monkeypatch.setattr(worker.cloudinit, "create_config_drive", lambda *a, **kw: seen.update(kw) or seed)
    monkeypatch.setattr(worker.libvirt_driver, "rebuild", lambda *a, **k: None)
    monkeypatch.setattr(worker, "expose_to_host_libvirt", lambda *paths: None)
    from services.compute_worker.app import image_manager
    monkeypatch.setattr(image_manager, "download_and_prepare_disk", lambda image, path, **kw: None)

    getattr(worker, action)("server-1", {
        "id": "server-1", "name": "web-3", "libvirt_domain_name": "vm", "instance_dir": str(tmp_path), "tap_name": "tap0",
        "flavor_snapshot": {"ram_mb": 512, "vcpus": 1}, "image": {"id": "img"}, "rescue_image_id": "img", "port": PORT,
        "disk_path": "/dev/vg/root", "config_drive_path": str(seed), "launch_index": 2})

    assert (seen["existing"], seen["launch_index"]) == (str(seed), 2)


def test_the_target_of_a_live_migration_makes_the_drive_the_guest_runs_with(tmp_path, monkeypatch):
    """The guest's definition comes from the source and names seed.vfat; a node set to iso9660 must not make seed.iso."""
    seen = {}
    monkeypatch.setattr(live_migration, "_instance_dir", lambda args: tmp_path)
    monkeypatch.setattr(live_migration, "_taps", lambda args: [])
    monkeypatch.setattr(live_migration.cloudinit, "create_config_drive",
                        lambda *a, **kw: seen.update(kw) or tmp_path / "seed.vfat")
    monkeypatch.setattr(live_migration.worker, "expose_to_host_libvirt", lambda *paths: None)

    live_migration.prepare({"id": "server-1", "name": "web-3", "port": PORT, "launch_index": 1,
                            "config_drive_path": "/src/server-1/seed.vfat"}, None)

    assert (seen["existing"], seen["launch_index"]) == ("/src/server-1/seed.vfat", 1)


@pytest.mark.parametrize("value,ok", [("", True), ("iso9660", True), ("VFAT", True), ("ntfs", False)])
def test_an_unknown_format_stops_the_worker_at_start(value, ok):
    r = subprocess.run([sys.executable, "-c", "from compute_worker.app import config; print(config.CONFIG_DRIVE_FORMAT)"],
                       cwd=SERVICES, env={**os.environ, "PYTHONPATH": str(SERVICES), "CONFIG_DRIVE_FORMAT": value},
                       capture_output=True, text=True)

    assert (r.returncode == 0) is ok, r.stderr
    if ok:
        assert r.stdout.strip() == (value.lower() or "iso9660")
    else:
        assert "CONFIG_DRIVE_FORMAT" in r.stderr and "ntfs" in r.stderr
