import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import database  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

def run(monkeypatch, args):
    calls = []

    def fake(method, url, profile="default", **kw):
        calls.append((method, url.replace(database.DEFAULT_URLS["database"], ""), kw.get("json")))
        return {"items": []}
    monkeypatch.setattr(database, "_api", fake)
    res = CliRunner().invoke(cli, ["-o", "json", "database", *args])
    assert res.exit_code == 0, res.output
    return calls

def test_backup_calls(monkeypatch):
    assert run(monkeypatch, ["backup", "create", "i1", "--name", "b"]) == [("post", "/instances/i1/backups", {"name": "b"})]
    assert run(monkeypatch, ["backup", "list"]) == [("get", "/backups", None)]
    assert run(monkeypatch, ["backup", "delete", "b1"]) == [("delete", "/backups/b1", None)]
    assert run(monkeypatch, ["backup", "restore", "b1", "r1", "--network", "n", "--image", "i", "--flavor", "f"]) == \
        [("post", "/backups/b1/restore", {"name": "r1", "network_id": "n", "image": "i", "flavor": "f"})]

def test_a_point_in_time(monkeypatch):
    assert run(monkeypatch, ["pitr", "enable", "i1"]) == [("put", "/instances/i1/pitr", {"keep_days": 7})]
    assert run(monkeypatch, ["pitr", "disable", "i1"]) == [("delete", "/instances/i1/pitr", None)]
    assert run(monkeypatch, ["restore-to-time", "i1", "r1", "--time", "2026-12-29 14:05:00", "--network", "n", "--image", "i", "--flavor", "f"]) == \
        [("post", "/instances/i1/restore-to-time", {"name": "r1", "time": "2026-12-29 14:05:00", "network_id": "n", "image": "i", "flavor": "f"})]

def test_the_times_that_can_be_restored(monkeypatch):
    monkeypatch.setattr(database, "_api", lambda *a, **k: {"ranges": [{"from": "2026-12-01T00:00:00Z", "until": "2026-12-02T00:00:00Z"}]})
    res = CliRunner().invoke(cli, ["database", "pitr", "show", "i1"])
    assert res.exit_code == 0 and "2026-12-02T00:00:00Z" in res.output

def test_replicas(monkeypatch):
    assert run(monkeypatch, ["replica", "create", "i1", "r1", "--flavor", "small"]) == [("post", "/instances/i1/replicas", {"name": "r1", "flavor": "small"})]
    assert run(monkeypatch, ["replica", "list", "i1"]) == [("get", "/instances/i1/replicas", None)]
    assert run(monkeypatch, ["replica", "rebuild", "r1", "--yes", "--image", "u2"]) == [("post", "/instances/r1/rebuild", {"image": "u2"})]
    assert run(monkeypatch, ["replica", "rebuild", "r1", "--yes"]) == [("post", "/instances/r1/rebuild", {})]

def promote(monkeypatch, lose, args=(), answer=""):
    calls = []

    def fake(method, url, profile="default", **kw):
        url = url.replace(database.DEFAULT_URLS["database"], "")
        calls.append((method, url, kw.get("json")))
        return {"id": "r1", "primary_id": "i1"} if url == "/instances/r1" else {"items": [{"id": "r1", "may_lose": lose}]} if method == "get" else {}
    monkeypatch.setattr(database, "_api", fake)
    res = CliRunner().invoke(cli, ["database", "promote", "r1", *args], input=answer)
    return res, [c for c in calls if c[0] == "post"]

def test_promote_says_what_would_be_lost_first(monkeypatch):
    res, sent = promote(monkeypatch, 0)
    assert res.exit_code == 0 and sent == [("post", "/instances/r1/promote", {"accept_loss": False})]   # the primary answers: nothing to ask
    res, sent = promote(monkeypatch, 12, answer="n\n")
    assert "up to 12 seconds" in res.output and res.exit_code == 1 and sent == []
    res, sent = promote(monkeypatch, None, answer="y\n")
    assert "an unknown time" in res.output and sent == [("post", "/instances/r1/promote", {"accept_loss": True})]
    res, sent = promote(monkeypatch, 12, ["--accept-loss"])
    assert res.exit_code == 0 and sent == [("post", "/instances/r1/promote", {"accept_loss": True})]
