"""The serial number of a data disk is the id of its volume: that is how a guest can tell which disk is which volume."""
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from services.compute_worker.app import libvirt_driver, volume_manager

VOLUME = "0b0b09c6-0362-414c-aaaf-8b73669078f1"


@pytest.mark.parametrize("path", ["/dev/vg/vol-1", "/volumes/vol-1.qcow2", "rbd:volumes/vol-1"])
def test_every_kind_of_data_disk_can_have_a_serial(path, monkeypatch):
    monkeypatch.setattr(libvirt_driver, "_rbd_parts", lambda p: ("volumes", "vol-1", [("192.0.2.1", "6789")]))
    disk = ET.fromstring(libvirt_driver.disk_device_xml(path, "sdb", serial=VOLUME))
    assert disk.findtext("serial") == VOLUME
    assert ET.fromstring(libvirt_driver.disk_device_xml(path, "sdb")).find("serial") is None


def test_an_attached_volume_has_its_id_as_serial(monkeypatch, tmp_path):
    disk = tmp_path / "vol.qcow2"
    disk.write_bytes(b"")
    seen = {}
    monkeypatch.setattr(volume_manager, "connect", lambda volume, rpc: Path(disk))
    monkeypatch.setattr(libvirt_driver, "attach_disk", lambda *a, **k: seen.update(k))
    volume_manager.attach_volume({"libvirt_domain_name": "vm", "volume": {"volume_id": VOLUME, "target_dev": "sdb"}}, None)
    assert seen["serial"] == VOLUME


def test_attach_disk_hands_the_serial_to_libvirt(monkeypatch):
    given = []

    class Domain:
        def isActive(self): return True
        def attachDeviceFlags(self, xml, flags): given.append(xml)

    monkeypatch.setattr(libvirt_driver, "lookup", lambda name: (type("C", (), {"close": lambda s: None})(), Domain()))
    libvirt_driver.attach_disk("vm", "/dev/vg/vol-1", "sdb", "raw", serial=VOLUME)
    assert ET.fromstring(given[0]).findtext("serial") == VOLUME
