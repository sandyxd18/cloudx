"""cloudx group-type, volume-group and group-snapshot (M2 part 4), and volume create --group."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import storage, volume_groups  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

URL = "http://volume.test:8004"


def _capture(monkeypatch, reply=None):
    calls = []

    def api(method, url, profile="default", **kw):
        calls.append((method, url.removeprefix(URL), kw.get("json"), kw.get("params")))
        return reply or {}
    for module in (storage, volume_groups):
        monkeypatch.setattr(module, "_api", api)
        monkeypatch.setattr(module, "DEFAULT_URLS", {"volume": URL})
    return calls


def run(*args):
    res = CliRunner().invoke(cli, list(args))
    assert res.exit_code == 0, res.output
    return res


def test_group_type_create_list_set_and_delete(monkeypatch):
    calls = _capture(monkeypatch, {"group_types": [{"id": "t1", "name": "gold", "consistent_snapshot": True}]})
    run("group-type", "create", "gold", "--consistent-snapshot", "--description", "d")
    run("group-type", "list")
    run("group-type", "set", "gold", "--no-consistent-snapshot")
    run("group-type", "delete", "gold")
    assert calls == [
        ("post", "/group-types", {"name": "gold", "description": "d", "specs": {"consistent_snapshot": True}}, None),
        ("get", "/group-types", None, None),
        ("patch", "/group-types/gold", {"specs": {"consistent_snapshot": False}}, None),
        ("delete", "/group-types/gold", None, None),
    ]


def test_volume_group_create_with_types_and_volumes(monkeypatch):
    calls = _capture(monkeypatch)
    run("volume-group", "create", "db", "--volume-type", "gp2", "--volume-type", "ceph-rbd", "--volume", "a", "--group-type", "consistency")
    assert calls == [("post", "/groups", {"name": "db", "volume_types": ["gp2", "ceph-rbd"], "volumes": ["a"],
                                          "group_type": "consistency"}, None)]


def test_volume_group_create_from_a_group_snapshot_or_another_group(monkeypatch):
    calls = _capture(monkeypatch)
    run("volume-group", "create", "db2", "--from-group-snapshot", "gs1")
    run("volume-group", "create", "db3", "--from-group", "db")
    assert calls[0][2] == {"name": "db2", "group_snapshot": "gs1"}
    assert calls[1][2] == {"name": "db3", "source_group": "db"}


def test_volume_group_members_rename_and_delete(monkeypatch):
    calls = _capture(monkeypatch, {"groups": []})
    run("volume-group", "list")
    run("volume-group", "show", "db")
    run("volume-group", "add-volume", "db", "a", "b")
    run("volume-group", "remove-volume", "db", "a")
    run("volume-group", "set", "db", "--name", "db-new")
    run("volume-group", "delete", "db")
    run("volume-group", "delete", "db", "--delete-volumes")
    assert calls == [
        ("get", "/groups", None, None),
        ("get", "/groups/db", None, None),
        ("post", "/groups/db/action", {"add_volumes": {"volumes": ["a", "b"]}}, None),
        ("post", "/groups/db/action", {"remove_volumes": {"volumes": ["a"]}}, None),
        ("patch", "/groups/db", {"name": "db-new"}, None),
        ("delete", "/groups/db", None, None),
        ("delete", "/groups/db", None, {"delete_volumes": "true"}),
    ]


def test_group_snapshot_create_list_show_delete(monkeypatch):
    calls = _capture(monkeypatch, {"group_snapshots": []})
    run("group-snapshot", "create", "db", "--name", "nightly")
    run("group-snapshot", "list")
    run("group-snapshot", "show", "nightly")
    run("group-snapshot", "delete", "nightly")
    assert calls == [
        ("post", "/group-snapshots", {"name": "nightly", "group": "db"}, None),
        ("get", "/group-snapshots", None, None),
        ("get", "/group-snapshots/nightly", None, None),
        ("delete", "/group-snapshots/nightly", None, None),
    ]


def test_volume_create_in_a_group(monkeypatch):
    calls = _capture(monkeypatch)
    run("volume", "create", "c", "--size", "1", "--group", "db")
    assert calls[0][2] == {"name": "c", "size": 1, "group": "db"}
