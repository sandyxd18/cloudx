"""Encrypted volumes on the compute node: a persistent libvirt passphrase secret per key (UUID derived from the key id, so a
guest started or migrated later finds it), the <encryption format='luks'> element under <source>, and the secret dropped when no
disk uses it any more."""
import uuid
import xml.etree.ElementTree as ET

import pytest
from services.compute_worker.app import libvirt_driver as drv
from services.compute_worker.app import live_migration, volume_manager
from shared import key_client

KEY = "sec-abc123"
PASS = "c2VjcmV0LXBhc3NwaHJhc2UtMzItYnl0ZXMhIQ=="


class FakeSecret:
    def __init__(self, conn, xml):
        self.conn, self.xml, self.value = conn, xml, None

    def setValue(self, value, flags=0):
        self.value = value

    def undefine(self):
        self.conn.secrets.pop(ET.fromstring(self.xml).findtext("uuid"), None)


class FakeDomain:
    def __init__(self, xml):
        self._xml = xml

    def XMLDesc(self, flags=0):
        return self._xml


class FakeConn:
    def __init__(self, domains=()):
        self.secrets, self.domains, self.closed = {}, list(domains), False

    def secretDefineXML(self, xml, flags=0):
        secret = FakeSecret(self, xml)
        self.secrets[ET.fromstring(xml).findtext("uuid")] = secret
        return secret

    def secretLookupByUUIDString(self, value):
        if value not in self.secrets:
            raise RuntimeError("Secret not found")
        return self.secrets[value]

    def listAllDomains(self, flags=0):
        return self.domains

    def close(self):
        self.closed = True


@pytest.fixture
def conn(monkeypatch):
    fake = FakeConn()
    monkeypatch.setattr(drv, "connect", lambda: fake)
    return fake


def _luks_uuid():
    return drv.luks_secret_uuid(KEY)


def test_the_secret_uuid_is_stable_and_differs_per_key():
    assert drv.luks_secret_uuid(KEY) == drv.luks_secret_uuid(KEY) != drv.luks_secret_uuid("sec-other")
    uuid.UUID(drv.luks_secret_uuid(KEY))


def test_ensure_defines_a_persistent_private_secret_with_the_passphrase(conn):
    value = drv.ensure_luks_secret(KEY, PASS)
    assert value == _luks_uuid()
    secret = conn.secrets[value]
    root = ET.fromstring(secret.xml)
    assert root.get("ephemeral") == "no" and root.get("private") == "yes"
    assert root.find("usage").get("type") == "volume" and KEY in root.find("usage/volume").text
    assert secret.value == PASS.encode() and conn.closed


def test_drop_removes_the_secret_and_a_missing_one_is_fine(conn):
    drv.ensure_luks_secret(KEY, PASS)
    drv.drop_luks_secret(KEY)
    assert conn.secrets == {}
    drv.drop_luks_secret(KEY)


def _domain_using(secret_uuid):
    return FakeDomain(f"<domain><devices><disk><source dev='/dev/x'><encryption format='luks'>"
                      f"<secret type='passphrase' uuid='{secret_uuid}'/></encryption></source></disk></devices></domain>")


def test_secret_in_use_looks_at_every_domain(conn):
    conn.domains = [FakeDomain("<domain><devices/></domain>")]
    assert drv.luks_secret_in_use(KEY) is False
    conn.domains.append(_domain_using(_luks_uuid()))
    assert drv.luks_secret_in_use(KEY) is True


@pytest.mark.parametrize("path, fmt", [("/dev/vg/vol-1", "raw"), ("/var/lib/cloudx/volumes/vol-1.qcow2", "qcow2")])
def test_block_and_file_disks_carry_the_encryption_inside_source(path, fmt):
    root = ET.fromstring(drv.disk_device_xml(path, "sdb", fmt, encryption_secret="u-1"))
    secret = root.find("source/encryption")
    assert secret.get("format") == "luks"
    assert secret.find("secret").attrib == {"type": "passphrase", "uuid": "u-1"}


def test_an_rbd_disk_carries_it_too(monkeypatch):
    monkeypatch.setattr(drv, "_rbd_parts", lambda path: ("volumes", "vol-1", [("10.0.0.1", "6789")]))
    root = ET.fromstring(drv.disk_device_xml("rbd:volumes/vol-1", "sdc", "raw", encryption_secret="u-1"))
    assert root.find("source/encryption/secret").get("uuid") == "u-1" and root.find("source/host") is not None


def test_a_plain_disk_has_no_encryption_element():
    for path in ("/dev/vg/vol-1", "/var/lib/cloudx/volumes/vol-1.qcow2"):
        assert ET.fromstring(drv.disk_device_xml(path, "sdb")).find(".//encryption") is None


@pytest.fixture
def attach(monkeypatch):
    calls = []
    monkeypatch.setattr(key_client, "fetch_passphrase", lambda key_id: PASS)
    monkeypatch.setattr(drv, "ensure_luks_secret", lambda key_id, passphrase: calls.append(("ensure", key_id, passphrase)) or "u-1")
    monkeypatch.setattr(drv, "drop_luks_secret", lambda key_id: calls.append(("drop", key_id)))
    monkeypatch.setattr(drv, "luks_secret_in_use", lambda key_id: calls.append(("in-use?", key_id)) or False)
    monkeypatch.setattr(drv, "attach_disk", lambda name, path, target, fmt, **kw: calls.append(("attach", kw)))
    monkeypatch.setattr(drv, "detach_disk", lambda *a, **k: calls.append(("detach",)))
    monkeypatch.setattr(volume_manager, "COMPUTE_HOST", "node-a")
    return calls


VOLUME = {"volume_id": "v1", "path": "/dev/vg/vol-1", "host": "node-a", "target_dev": "sdb"}


def _payload(**extra):
    return {"libvirt_domain_name": "dom", "volume": {**VOLUME, **extra}}


def test_attach_defines_the_secret_before_attaching_with_it(attach, tmp_path, monkeypatch):
    monkeypatch.setattr(type(volume_manager.Path("/")), "exists", lambda self: True)
    volume_manager.attach_volume(_payload(encryption_key_id=KEY), rpc=None)
    assert attach == [("ensure", KEY, PASS), ("attach", {"serial": "v1", "encryption_secret": "u-1"})]


def test_attach_of_a_plain_volume_does_not_touch_keys_or_pass_the_argument(attach, monkeypatch):
    monkeypatch.setattr(type(volume_manager.Path("/")), "exists", lambda self: True)
    volume_manager.attach_volume(_payload(), rpc=None)
    assert attach == [("attach", {"serial": "v1"})]


def test_a_failed_attach_drops_the_secret_it_defined(attach, monkeypatch):
    monkeypatch.setattr(type(volume_manager.Path("/")), "exists", lambda self: True)
    monkeypatch.setattr(drv, "attach_disk", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no")))
    with pytest.raises(RuntimeError):
        volume_manager.attach_volume(_payload(encryption_key_id=KEY), rpc=None)
    assert ("drop", KEY) in attach


def test_detach_drops_the_secret_when_no_disk_uses_it(attach):
    volume_manager.detach_volume(_payload(encryption_key_id=KEY), rpc=None)
    assert attach == [("detach",), ("in-use?", KEY), ("drop", KEY)]


def test_detach_keeps_a_secret_another_disk_still_uses(attach, monkeypatch):
    monkeypatch.setattr(drv, "luks_secret_in_use", lambda key_id: True)
    volume_manager.detach_volume(_payload(encryption_key_id=KEY), rpc=None)
    assert ("drop", KEY) not in attach


def test_live_migration_prepare_defines_the_secrets_of_encrypted_disks(attach, monkeypatch, tmp_path):
    monkeypatch.setattr(live_migration, "_refuse_a_shared_initiator_name", lambda args: None)
    monkeypatch.setattr(live_migration, "_instance_dir", lambda args: tmp_path / "inst")
    monkeypatch.setattr(live_migration, "_taps", lambda args: [])
    monkeypatch.setattr(live_migration.worker, "_nics_of", lambda sid, args: (None, [], None))
    monkeypatch.setattr(live_migration.cloudinit, "create_config_drive", lambda *a, **k: tmp_path / "seed.iso")
    monkeypatch.setattr(live_migration.worker, "expose_to_host_libvirt", lambda *a, **k: None)
    monkeypatch.setattr(live_migration, "_server_id", lambda args: "srv")
    args = {"_volumes": [{"volume_id": "v1", "path": "/dev/vg/vol-1", "host": "node-a", "encryption_key_id": KEY},
                         {"volume_id": "v2", "path": "/dev/vg/vol-2", "host": "node-a"}]}
    live_migration.prepare(args, rpc=None)
    assert [c for c in attach if c[0] == "ensure"] == [("ensure", KEY, PASS)]
