"""A root volume on the NFS share that is missing because the share is not mounted (the boot-time mount timed out
and nothing retried it): the worker mounts the share once and goes on; if that fails it says the share is the problem."""
import pytest

from services.compute_worker.app import worker


def payload(path):
    return {
        "name": "vm1",
        "flavor_snapshot": {"vcpus": 1, "ram_mb": 512, "disk_gb": 1},
        "root_volume": {"path": str(path)},
        "port": {"logical_port_name": "lp1", "mac_address": "02:00:00:00:00:01", "fixed_ip": "10.0.0.5"},
    }


class Share:
    """The NFS directory of a node: `volume` is only there once `mount` has run (when mounting works)."""

    def __init__(self, tmp_path, monkeypatch, mounted=False, mount_works=True):
        self.dir = tmp_path / "volumes"
        self.dir.mkdir()
        self.volume = self.dir / "vol-1.qcow2"
        self.mounted, self.mount_works, self.mount_calls = mounted, mount_works, []
        if mounted:
            self.volume.write_bytes(b"")
        monkeypatch.setattr(worker, "STORAGE_NFS_DIR", self.dir)
        monkeypatch.setattr(worker.os.path, "ismount", lambda p: self.mounted and str(p) == str(self.dir))
        monkeypatch.setattr(worker, "run", self.run)

    def run(self, cmd, **kwargs):
        self.mount_calls.append(list(cmd))
        if self.mount_works:
            self.mounted = True
            self.volume.write_bytes(b"")
        return type("R", (), {"returncode": 0 if self.mount_works else 32})()


@pytest.fixture
def spawn_env(tmp_path, monkeypatch):
    seed = tmp_path / "seed.iso"
    seed.write_bytes(b"")
    defined = []
    monkeypatch.setattr(worker, "ensure_host_ready", lambda: None)
    monkeypatch.setattr(worker, "INSTANCE_DIR", tmp_path / "instances")
    monkeypatch.setattr(worker.cloudinit, "create_config_drive", lambda *a, **k: seed)
    monkeypatch.setattr(worker.network_manager, "create_tap", lambda tap: None)
    monkeypatch.setattr(worker.network_manager, "bind_tap_to_ovs", lambda *a, **k: None)
    monkeypatch.setattr(worker.network_manager, "delete_tap", lambda tap: None)
    monkeypatch.setattr(worker.libvirt_driver, "define_and_start", defined.append)
    return defined


def test_an_unmounted_share_is_mounted_and_the_server_starts(spawn_env, tmp_path, monkeypatch):
    share = Share(tmp_path, monkeypatch)

    result = worker.spawn_server("srv-1", payload(share.volume))

    assert share.mount_calls == [["mount", str(share.dir)]]
    assert result["disk_path"] == str(share.volume)
    assert len(spawn_env) == 1


def test_a_share_that_cannot_be_mounted_is_named_in_the_error(spawn_env, tmp_path, monkeypatch):
    share = Share(tmp_path, monkeypatch, mount_works=False)

    with pytest.raises(RuntimeError, match=r"root volume path does not exist: .*the NFS share .* is not mounted on this node"):
        worker.spawn_server("srv-2", payload(share.volume))

    assert spawn_env == []


def test_a_mounted_share_is_not_mounted_again_and_a_missing_file_is_still_an_error(spawn_env, tmp_path, monkeypatch):
    share = Share(tmp_path, monkeypatch, mounted=True)

    with pytest.raises(RuntimeError, match="root volume path does not exist") as caught:
        worker.spawn_server("srv-3", payload(share.dir / "other.qcow2"))

    assert share.mount_calls == []
    assert "not mounted" not in str(caught.value)


def test_a_missing_file_outside_the_share_never_runs_mount(spawn_env, tmp_path, monkeypatch):
    share = Share(tmp_path, monkeypatch)

    with pytest.raises(RuntimeError, match="root volume path does not exist"):
        worker.spawn_server("srv-4", payload(tmp_path / "elsewhere" / "gone.qcow2"))

    assert share.mount_calls == []
