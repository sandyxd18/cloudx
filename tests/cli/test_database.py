import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import database as dbc  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

def run(monkeypatch, args, code=0):
    calls = []

    def fake(method, url, profile="default", **kw):
        calls.append((method, url.replace(dbc.DEFAULT_URLS["database"], ""), kw.get("json")))
        return {"items": [], "available": [{"name": "work_mem", "min": 1, "max": 9, "unit": "MB", "description": "d"}], "settings": {}}
    monkeypatch.setattr(dbc, "_api", fake)
    res = CliRunner().invoke(cli, ["-o", "json", "database", *args])
    assert res.exit_code == code, res.output
    return calls

def test_calls(monkeypatch):
    assert run(monkeypatch, ["create", "db1", "--engine", "postgresql", "--backend", "vm", "--network", "n1", "--image", "ubuntu",
                             "--flavor", "small", "--storage", "block", "--size", "5", "--allowed-cidr", "10.0.0.0/24"]) == [
        ("post", "/instances", {"name": "db1", "engine": "postgresql", "backend": "vm", "network_id": "n1", "storage": "block",
                                "size_gb": 5, "image": "ubuntu", "flavor": "small", "allowed_cidr": "10.0.0.0/24"})]
    assert run(monkeypatch, ["create", "c", "--engine", "mariadb", "--backend", "container", "--network", "n1"]) == [
        ("post", "/instances", {"name": "c", "engine": "mariadb", "backend": "container", "network_id": "n1", "storage": "local"})]
    assert run(monkeypatch, ["stop", "d1"]) == [("post", "/instances/d1/stop", None)]
    assert run(monkeypatch, ["delete", "d1"]) == [("delete", "/instances/d1", None)]

def test_users_and_databases(monkeypatch):
    assert run(monkeypatch, ["db", "list", "d1"]) == [("get", "/instances/d1/databases", None)]
    assert run(monkeypatch, ["db", "create", "d1", "toko"]) == [("post", "/instances/d1/databases", {"name": "toko"})]
    assert run(monkeypatch, ["db", "delete", "d1", "toko"]) == [("delete", "/instances/d1/databases/toko", None)]
    assert run(monkeypatch, ["user", "list", "d1"]) == [("get", "/instances/d1/users", None)]
    assert run(monkeypatch, ["user", "create", "d1", "ana", "--database", "toko", "--database", "gudang"]) == [
        ("post", "/instances/d1/users", {"name": "ana", "databases": ["toko", "gudang"]})]
    assert run(monkeypatch, ["user", "set-password", "d1", "ana"]) == [("post", "/instances/d1/users/ana/password", {})]
    assert run(monkeypatch, ["user", "grant", "d1", "ana", "toko"]) == [("put", "/instances/d1/users/ana/databases/toko", None)]
    assert run(monkeypatch, ["user", "revoke", "d1", "ana", "toko"]) == [("delete", "/instances/d1/users/ana/databases/toko", None)]
    assert run(monkeypatch, ["user", "delete", "d1", "ana"]) == [("delete", "/instances/d1/users/ana", None)]

def test_changes(monkeypatch):
    assert run(monkeypatch, ["restart", "d1"]) == [("post", "/instances/d1/restart", None)]
    assert run(monkeypatch, ["resize", "d1", "--flavor", "medium", "--size", "8"]) == [("patch", "/instances/d1", {"flavor": "medium", "size_gb": 8})]
    assert run(monkeypatch, ["resize", "d1", "--size", "8"]) == [("patch", "/instances/d1", {"size_gb": 8})]
    assert run(monkeypatch, ["resize", "d1"], code=2) == []
    assert run(monkeypatch, ["reset-password", "d1"]) == [("post", "/instances/d1/reset-password", {})]

def test_settings(monkeypatch):
    assert run(monkeypatch, ["settings", "d1"]) == run(monkeypatch, ["settings", "d1", "--available"]) == [("get", "/instances/d1/settings", None)]
    assert run(monkeypatch, ["settings", "d1", "--set", "work_mem=8", "--set", "log_min_duration_statement=-1", "--unset", "shared_buffers"]) == [
        ("patch", "/instances/d1/settings", {"settings": {"shared_buffers": None, "work_mem": 8, "log_min_duration_statement": -1}})]
    assert run(monkeypatch, ["settings", "d1", "--set", "work_mem=8MB"], code=2) == []
