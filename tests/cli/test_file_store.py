import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

import pytest  # noqa: E402
from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import file_store as fsc  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

def run(monkeypatch, args):
    calls = []

    def fake(method, url, profile="default", **kw):
        calls.append((method, url.replace(fsc.DEFAULT_URLS["file_store"], ""), kw.get("json")))
        return {"items": []}
    monkeypatch.setattr(fsc, "_api", fake)
    res = CliRunner().invoke(cli, ["-o", "json", "file-store", *args])
    assert res.exit_code == 0, res.output
    return calls

def test_calls(monkeypatch):
    assert run(monkeypatch, ["network", "create", "sn", "--network", "n1"]) == [
        ("post", "/share-networks", {"name": "sn", "network_id": "n1"})]
    assert run(monkeypatch, ["share", "create", "s", "--size", "2", "--network", "sn1"]) == [
        ("post", "/shares", {"name": "s", "size_gb": 2, "share_network_id": "sn1"})]
    assert run(monkeypatch, ["share", "extend", "s1", "5"]) == [("post", "/shares/s1/extend", {"size_gb": 5})]
    assert run(monkeypatch, ["access", "add", "s1", "10.0.0.5", "--level", "ro"]) == [
        ("post", "/shares/s1/access", {"to": "10.0.0.5", "level": "ro"})]
    assert run(monkeypatch, ["access", "remove", "s1", "r1"]) == [("delete", "/shares/s1/access/r1", None)]
    assert run(monkeypatch, ["access", "remove", "s1", "10.0.0.0/24"]) == [("delete", "/shares/s1/access/10.0.0.0%2F24", None)]
    assert run(monkeypatch, ["share", "create", "s", "--snapshot", "x", "--network", "sn1"]) == [
        ("post", "/shares", {"name": "s", "share_network_id": "sn1", "snapshot_id": "x"})]
    assert run(monkeypatch, ["share", "shrink", "s 1", "2"]) == [("post", "/shares/s%201/shrink", {"size_gb": 2})]
    assert run(monkeypatch, ["share", "revert", "s1", "x", "--yes"]) == [("post", "/shares/s1/revert", {"snapshot_id": "x"})]
    assert run(monkeypatch, ["share", "rename", "s1", "t"]) == [("patch", "/shares/s1", {"name": "t"})]
    assert run(monkeypatch, ["snapshot", "create", "s1", "x"]) == [("post", "/snapshots", {"share_id": "s1", "name": "x"})]
    assert run(monkeypatch, ["snapshot", "list", "--share", "s1"]) == [("get", "/snapshots?share_id=s1", None)]
    assert run(monkeypatch, ["snapshot", "delete", "x"]) == [("delete", "/snapshots/x", None)]
    assert run(monkeypatch, ["share", "delete", "s1"]) == [("delete", "/shares/s1", None)]

def test_going_back_asks_first(monkeypatch):
    monkeypatch.setattr(fsc, "_api", lambda *a, **k: pytest.fail("asked the API"))
    res = CliRunner().invoke(cli, ["file-store", "share", "revert", "s1", "x"], input="n\n")
    assert res.exit_code == 1 and "is lost" in res.output

def test_a_share_needs_a_size_or_a_snapshot(monkeypatch):
    res = CliRunner().invoke(cli, ["file-store", "share", "create", "s", "--network", "n"])
    assert res.exit_code == 2 and "--size" in res.output

def test_smb(monkeypatch):
    calls = run(monkeypatch, ["network", "create", "win", "--network", "n1", "--protocol", "smb"])
    assert calls == [("post", "/share-networks", {"name": "win", "network_id": "n1", "protocol": "smb"})]
    assert run(monkeypatch, ["network", "password", "win"]) == [("post", "/share-networks/win/password", None)]


def test_types_nodes_and_moves(monkeypatch):
    assert run(monkeypatch, ["network", "create", "sn", "--network", "n1", "--type", "ceph"]) == [
        ("post", "/share-networks", {"name": "sn", "network_id": "n1", "share_type": "ceph"})]
    assert run(monkeypatch, ["network", "move", "sn"]) == [("post", "/share-networks/sn/move", {})]
    assert run(monkeypatch, ["network", "move", "sn", "--host", "b"]) == [("post", "/share-networks/sn/move", {"host": "b"})]
    assert run(monkeypatch, ["type", "list"]) == [("get", "/share-types", None)]
    assert run(monkeypatch, ["node", "list"]) == [("get", "/nodes", None)]
    assert run(monkeypatch, ["node", "disable", "b"]) == [("patch", "/nodes/b", {"enabled": False})]
    assert run(monkeypatch, ["node", "enable", "b"]) == [("patch", "/nodes/b", {"enabled": True})]
