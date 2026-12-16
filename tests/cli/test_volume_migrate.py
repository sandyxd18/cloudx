import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import storage  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


def _capture(monkeypatch, answer=None):
    calls = []
    monkeypatch.setattr(storage, "_api", lambda method, url, profile="default", **kw: calls.append((method, url, kw.get("json"))) or (answer or {"migration_status": "migrating", "online": True, "volume_id": "v1"}))
    monkeypatch.setattr(storage, "DEFAULT_URLS", {"volume": "http://volume.test:8004"})
    return calls


def test_migrate_posts_the_target_backend_to_the_action_route(monkeypatch):
    calls = _capture(monkeypatch)

    res = CliRunner().invoke(cli, ["volume", "migrate", "data1", "--backend", "ceph"])

    assert res.exit_code == 0, res.output
    assert calls == [("post", "http://volume.test:8004/volumes/data1/action", {"os-migrate_volume": {"host": "block_store@ceph#ceph", "backend": "ceph"}})]
    assert "online" in res.output.lower() and "migrating" in res.output.lower()


def test_a_cold_migration_is_reported_as_such(monkeypatch):
    _capture(monkeypatch, {"migration_status": "migrating", "volume_id": "v1", "target_host": "block_store@lvm#lvm"})

    res = CliRunner().invoke(cli, ["volume", "migrate", "data1", "--backend", "lvm"])

    assert res.exit_code == 0 and "online" not in res.output.lower()


def test_nfs_is_offered_as_a_target(monkeypatch):
    calls = _capture(monkeypatch)

    res = CliRunner().invoke(cli, ["volume", "migrate", "data1", "--backend", "nfs"])

    assert res.exit_code == 0, res.output
    assert calls[0][2] == {"os-migrate_volume": {"host": "block_store@nfs#nfs", "backend": "nfs"}}


def test_an_unknown_backend_is_not_offered(monkeypatch):
    calls = _capture(monkeypatch)

    res = CliRunner().invoke(cli, ["volume", "migrate", "data1", "--backend", "zfs"])

    assert res.exit_code != 0 and "nfs" in res.output and calls == []


def test_a_node_is_named_in_the_body(monkeypatch):
    calls = _capture(monkeypatch, {"migration_status": "migrating", "online": True, "volume_id": "v1", "node": "comp02"})

    res = CliRunner().invoke(cli, ["volume", "migrate", "data1", "--backend", "lvm", "--node", "comp02"])

    assert res.exit_code == 0, res.output
    assert calls[0][2] == {"os-migrate_volume": {"host": "block_store@lvm#lvm", "backend": "lvm", "node": "comp02"}}
    assert "comp02" in res.output


def test_a_node_with_the_ceph_backend_is_a_usage_error(monkeypatch):
    calls = _capture(monkeypatch)

    res = CliRunner().invoke(cli, ["volume", "migrate", "data1", "--backend", "ceph", "--node", "comp02"])

    assert res.exit_code == 2 and "--node" in res.output and calls == []


def test_migrate_cancel_posts_the_cancel_action(monkeypatch):
    calls = _capture(monkeypatch, {"cancel": "requested", "volume_id": "v1"})

    res = CliRunner().invoke(cli, ["volume", "migrate-cancel", "data1"])

    assert res.exit_code == 0, res.output
    assert calls == [("post", "http://volume.test:8004/volumes/data1/action", {"os-migrate_volume_cancel": {}})]
    assert "cancel" in res.output.lower() and "volume show data1" in res.output


def test_migrate_cancel_of_a_cold_move_says_the_volume_comes_back_available(monkeypatch):
    _capture(monkeypatch, {"cancel": "requested", "volume_id": "v1", "online": False})

    res = CliRunner().invoke(cli, ["volume", "migrate-cancel", "data1"])

    assert res.exit_code == 0, res.output
    assert "`available`" in res.output and "cold migration cancelled on request" in res.output


def test_migrate_cancel_of_an_online_move_says_the_volume_comes_back_in_use(monkeypatch):
    _capture(monkeypatch, {"cancel": "requested", "volume_id": "v1", "online": True})

    res = CliRunner().invoke(cli, ["volume", "migrate-cancel", "data1"])

    assert "`in-use`" in res.output and "online migration cancelled on request" in res.output


def test_the_help_no_longer_says_a_cold_move_skips_nfs():
    res = CliRunner().invoke(cli, ["volume", "migrate", "--help"])

    assert "not from or to NFS" not in res.output
