"""A server rebuilt on another node in SHUTOFF (cold migration or evacuation of a stopped server) is defined there but not
started: before, the build booted the guest and then powered it off, so a stopped server ran for about a minute and wrote
to its disks."""
import pytest

pytest.importorskip("fastapi")

import services.compute_worker.app.main as main  # noqa: E402
from services.compute_worker.app import libvirt_driver as drv, worker  # noqa: E402

PORT = {"id": "p1", "logical_port_name": "lp", "mac_address": "02:00:00:00:00:01", "fixed_ip": "10.0.0.5",
        "cidr": "10.0.0.0/24", "gateway_ip": "10.0.0.1"}


@pytest.fixture
def host(tmp_path, monkeypatch):
    seed, disk = tmp_path / "seed.iso", tmp_path / "root.raw"
    seed.write_bytes(b"")
    disk.write_bytes(b"")
    seen = []
    monkeypatch.setattr(worker, "ensure_host_ready", lambda: None)
    monkeypatch.setattr(worker, "INSTANCE_DIR", tmp_path / "instances")
    monkeypatch.setattr(worker.cloudinit, "create_config_drive", lambda *a, **k: seed)
    monkeypatch.setattr(worker.network_manager, "create_tap", lambda tap: None)
    monkeypatch.setattr(worker.network_manager, "bind_tap_to_ovs", lambda *a: None)
    monkeypatch.setattr(worker.libvirt_driver, "define_and_start", lambda xml: seen.append("define+start"))
    monkeypatch.setattr(worker.libvirt_driver, "define", lambda xml: seen.append("define"), raising=False)

    def spawn(**extra):
        worker.spawn_server("srv-1", {"name": "vm1", "flavor_snapshot": {"vcpus": 1, "ram_mb": 512, "disk_gb": 1},
                                      "root_volume": {"path": str(disk)}, "port": PORT, **extra})
        return seen

    return spawn


def test_a_build_for_a_stopped_server_only_defines_the_domain(host):
    assert host(_target_status="SHUTOFF") == ["define"]


@pytest.mark.parametrize("extra", [{}, {"_target_status": "ACTIVE"}])
def test_any_other_build_starts_it(host, extra):
    assert host(**extra) == ["define+start"]


def test_define_does_not_start_the_domain(monkeypatch):
    seen = []

    class Domain:
        def create(self):
            seen.append("create")

    class Conn:
        def defineXML(self, xml):
            seen.append("define")
            return Domain()

        def close(self):
            seen.append("close")

    monkeypatch.setattr(drv, "connect", lambda: Conn())

    drv.define("<domain/>")

    assert seen == ["define", "close"]


@pytest.fixture
def build(monkeypatch):
    seen = {"stopped": [], "attached": [], "updates": []}
    monkeypatch.setattr(main, "endpoint", lambda *a, **k: "http://bs.test")
    monkeypatch.setattr(main, "_probe_block_store_url", lambda url: url)

    class Reply:
        status_code = 200

        def __init__(self, url):
            self.url = url

        def json(self):
            return {"status": "available", "path": "/dev/vg/x", "host": "n2"}

    monkeypatch.setattr(main.requests, "get", lambda url, **k: Reply(url))
    monkeypatch.setattr(main, "conductor_update_server", lambda sid, fields: seen["updates"].append(fields))
    monkeypatch.setattr(main, "conductor_mark_error", lambda sid, msg: seen["updates"].append({"error": msg}))
    monkeypatch.setattr(main, "_notify_action_finish", lambda *a, **k: None)
    monkeypatch.setattr(main, "_http_post", lambda *a, **k: {})
    monkeypatch.setattr(main.volume_manager, "connect", lambda vol, rpc: "/dev/vol")
    monkeypatch.setattr(main.volume_manager, "luks_secret_for", lambda vol: None)
    monkeypatch.setattr(main.volume_manager, "qos_limits", lambda vol: {})
    monkeypatch.setattr(main.worker, "spawn_server", lambda sid, args: {"libvirt_domain_name": "dom-1", "host": "n2"})
    monkeypatch.setattr(main.libvirt_driver, "stop", lambda name: seen["stopped"].append(name))
    monkeypatch.setattr(main.libvirt_driver, "attach_disk", lambda name, path, **k: seen["attached"].append((name, k.get("target_dev"))))

    def run(status):
        main.handle_build_instance({"id": "srv-1", "_root_volume_id": "vol-root", "_block_store_url": "http://bs.test",
                                    "root_volume": {}, "_data_volumes": [{"id": "vol-data", "target_device": "sdb"}],
                                    "_target_status": status})
        return seen

    return run


def test_a_stopped_server_is_not_powered_off_after_the_build_and_keeps_its_data_disk(build):
    seen = build("SHUTOFF")

    assert seen["stopped"] == []
    assert seen["attached"] == [("dom-1", "sdb")]   # written to the definition: the domain is not running
    assert seen["updates"][-1]["status"] == "SHUTOFF"
