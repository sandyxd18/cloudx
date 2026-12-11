"""An encrypted root disk: the build defines the libvirt secret of the root volume's key on the node and the root <disk>
carries <encryption format='luks'>; deleting the server drops the secret when no other disk of the node names it."""
import xml.etree.ElementTree as ET

import pytest
from services.compute_worker.app import libvirt_driver as drv
from services.compute_worker.app import main as worker_main
from services.compute_worker.app import volume_manager, worker

KEY = "sec-root"
SECRET = drv.luks_secret_uuid(KEY)


def root_disk(xml):
    return next(d for d in ET.fromstring(xml).findall("./devices/disk") if d.find("target").get("dev") == "sda")


def encryption_secret(disk):
    enc = disk.find("./source/encryption")
    return None if enc is None else (enc.get("format"), enc.find("secret").get("type"), enc.find("secret").get("uuid"))


@pytest.mark.parametrize("path", ["/dev/vg/vol-1", "rbd:volumes/vol-1", "/mnt/nfs/vol-1.qcow2"])
def test_the_root_disk_carries_the_luks_secret_on_every_backend(path):
    xml = drv.domain_xml("vm", 512, 1, path, "/seed.iso", "tap1", "02:00:00:00:00:01", root_encryption_secret=SECRET)
    assert encryption_secret(root_disk(xml)) == ("luks", "passphrase", SECRET)


def test_a_plain_root_disk_has_no_encryption():
    xml = drv.domain_xml("vm", 512, 1, "/dev/vg/vol-1", "/seed.iso", "tap1", "02:00:00:00:00:01")
    assert encryption_secret(root_disk(xml)) is None


@pytest.fixture
def spawn_env(tmp_path, monkeypatch):
    seed = tmp_path / "seed.iso"
    seed.write_bytes(b"")
    defined, secrets = [], []
    monkeypatch.setattr(worker, "ensure_host_ready", lambda: None)
    monkeypatch.setattr(worker, "INSTANCE_DIR", tmp_path / "instances")
    monkeypatch.setattr(worker.Path, "exists", lambda self: True)
    monkeypatch.setattr(worker, "expose_to_host_libvirt", lambda *a, **k: None)
    monkeypatch.setattr(worker.cloudinit, "create_config_drive", lambda *a, **k: seed)
    monkeypatch.setattr(worker.network_manager, "create_tap", lambda tap: None)
    monkeypatch.setattr(worker.network_manager, "bind_tap_to_ovs", lambda *a, **k: None)
    monkeypatch.setattr(worker.network_manager, "delete_tap", lambda tap: None)
    monkeypatch.setattr(worker.libvirt_driver, "define_and_start", defined.append)
    monkeypatch.setattr(volume_manager, "luks_secret_for", lambda vol: secrets.append(vol.get("encryption_key_id")) or
                        (drv.luks_secret_uuid(vol["encryption_key_id"]) if vol.get("encryption_key_id") else None))
    return defined, secrets


def _payload(**root):
    return {"name": "vm1", "flavor_snapshot": {"vcpus": 1, "ram_mb": 512, "disk_gb": 1},
            "root_volume": {"path": "/dev/vg/root", **root},
            "port": {"logical_port_name": "lp1", "mac_address": "02:00:00:00:00:01", "fixed_ip": "10.0.0.5"}}


def test_spawn_unlocks_an_encrypted_root_volume_on_this_node(spawn_env):
    defined, secrets = spawn_env
    worker.spawn_server("srv-1", _payload(encryption_key_id=KEY))
    assert secrets == [KEY] and encryption_secret(root_disk(defined[0])) == ("luks", "passphrase", SECRET)


def test_spawn_of_a_plain_root_volume_reads_no_key(spawn_env):
    defined, secrets = spawn_env
    worker.spawn_server("srv-1", _payload())
    assert secrets in ([], [None]) and encryption_secret(root_disk(defined[0])) is None


def test_the_build_handler_takes_the_key_id_from_the_polled_root_volume(monkeypatch):
    spawned = []
    ready = {"status": "available", "path": "/dev/vg/root", "host": None, "encryption_key_id": KEY}
    monkeypatch.setattr(worker_main, "endpoint", lambda *a, **k: "http://bs.test")
    monkeypatch.setattr(worker_main, "poll_root_volume", lambda *a: ready)
    monkeypatch.setattr(worker_main.volume_manager, "connect", lambda vol, rpc: "/dev/vg/root")
    monkeypatch.setattr(worker_main.worker, "spawn_server", lambda server_id, args: spawned.append(args["root_volume"]) or {})
    monkeypatch.setattr(worker_main, "conductor_update_server", lambda *a, **k: None)
    monkeypatch.setattr(worker_main, "_notify_action_finish", lambda *a, **k: None)
    monkeypatch.setattr(worker_main, "_probe_block_store_url", lambda url: url)
    monkeypatch.setattr(worker_main, "_http_post", lambda *a, **k: {})

    worker_main.handle_build_instance({"id": "srv-1", "_root_volume_id": "vol-1", "root_volume": {"id": "vol-1", "path": ""}})

    assert spawned[0]["encryption_key_id"] == KEY


def test_dropping_a_domain_drops_the_secrets_of_its_disks_that_no_other_domain_names(monkeypatch, tmp_path):
    """Delete and the source side of a cold migration both go through delete_server: the secrets its disks named go,
    unless another guest of the node still names them (a volume attached to two servers)."""
    steps = []
    monkeypatch.setattr(worker.libvirt_driver, "disk_luks_secrets", lambda name: steps.append(("read", name)) or ["u-root", "u-data"])
    monkeypatch.setattr(worker.libvirt_driver, "delete", lambda name: steps.append(("delete", name)))
    monkeypatch.setattr(worker.libvirt_driver, "drop_unused_luks_secrets", lambda uuids: steps.append(("drop", list(uuids))))
    monkeypatch.setattr(worker.network_manager, "delete_tap", lambda tap: None)
    monkeypatch.setattr(worker, "INSTANCE_DIR", tmp_path)
    worker.delete_server("srv-1", {"libvirt_domain_name": "vm-1"})
    assert steps == [("read", "vm-1"), ("delete", "vm-1"), ("drop", ["u-root", "u-data"])]


class _Secret:
    def __init__(self, conn, uuid):
        self.conn, self.uuid = conn, uuid

    def undefine(self):
        self.conn.secrets.discard(self.uuid)


class _Domain:
    def __init__(self, uuids):
        self.xml = "<domain><devices>" + "".join(
            f"<disk><source dev='/dev/x'><encryption format='luks'><secret type='passphrase' uuid='{u}'/></encryption></source></disk>"
            for u in uuids) + "<disk><source protocol='rbd'/><auth><secret type='ceph' uuid='ceph-1'/></auth></disk></devices></domain>"

    def XMLDesc(self, flags=0):
        return self.xml


class _Conn:
    def __init__(self, domains, secrets):
        self.domains, self.secrets = domains, set(secrets)

    def lookupByName(self, name):
        return self.domains[name]

    def listAllDomains(self, flags=0):
        return list(self.domains.values())

    def secretLookupByUUIDString(self, uuid):
        if uuid not in self.secrets:
            raise RuntimeError("no secret")
        return _Secret(self, uuid)

    def close(self):
        pass


def test_the_secrets_of_a_domain_are_its_luks_ones_only(monkeypatch):
    conn = _Conn({"vm-1": _Domain(["u-root", "u-data"])}, [])
    monkeypatch.setattr(drv, "connect", lambda: conn)
    assert drv.disk_luks_secrets("vm-1") == ["u-root", "u-data"] and drv.disk_luks_secrets("gone") == []


def test_only_secrets_no_domain_names_any_more_are_dropped(monkeypatch):
    conn = _Conn({"vm-2": _Domain(["u-shared"])}, ["u-root", "u-shared", "ceph-1"])
    monkeypatch.setattr(drv, "connect", lambda: conn)
    drv.drop_unused_luks_secrets(["u-root", "u-shared", "u-missing"])
    assert conn.secrets == {"u-shared", "ceph-1"}


def test_a_domain_whose_secrets_cannot_be_read_is_still_dropped(monkeypatch, tmp_path):
    deleted = []
    def boom(name):
        raise RuntimeError("libvirt down")
    monkeypatch.setattr(worker.libvirt_driver, "disk_luks_secrets", boom)
    monkeypatch.setattr(worker.libvirt_driver, "delete", deleted.append)
    monkeypatch.setattr(worker.libvirt_driver, "drop_unused_luks_secrets", lambda uuids: None)
    monkeypatch.setattr(worker.network_manager, "delete_tap", lambda tap: None)
    monkeypatch.setattr(worker, "INSTANCE_DIR", tmp_path)
    worker.delete_server("srv-1", {"libvirt_domain_name": "vm-1"})
    assert deleted == ["vm-1"]
