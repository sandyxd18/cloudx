import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import ha  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

def run(monkeypatch, args):
    calls = []

    def fake(method, url, profile="default", **kw):
        calls.append((method, url.replace(ha.DEFAULT_URLS["ha"], "")))
        return {"items": []}
    monkeypatch.setattr(ha, "_api", fake)
    res = CliRunner().invoke(cli, ["-o", "json", "ha", *args])
    assert res.exit_code == 0, res.output
    return calls

def test_calls(monkeypatch):
    assert run(monkeypatch, ["protect", "s1"]) == [("put", "/protected/s1")]
    assert run(monkeypatch, ["unprotect", "s1"]) == [("delete", "/protected/s1")]
    assert run(monkeypatch, ["hosts"]) == [("get", "/hosts")]
    assert run(monkeypatch, ["reset", "h1"]) == [("post", "/hosts/h1/reset")]
    assert run(monkeypatch, ["recoveries"]) == [("get", "/recoveries")]
    assert run(monkeypatch, ["recovery", "retry", "r1"]) == [("post", "/recoveries/r1/retry")]
    assert run(monkeypatch, ["notifications"]) == [("get", "/notifications")]
    assert run(monkeypatch, ["notify", "h1", "--source", "pacemaker"]) == [("post", "/notifications")]

def test_hosts_table_shows_the_node_address(monkeypatch):
    item = {"host": "comp02", "state": "up", "last_seen": "t", "fails": 0, "has_iqn": True, "address": "172.20.0.178"}
    monkeypatch.setattr(ha, "_api", lambda *a, **k: {"items": [item]})

    res = CliRunner().invoke(cli, ["ha", "hosts"])

    assert res.exit_code == 0, res.output
    assert "address" in res.output and "172.20.0.178" in res.output


def test_segments_and_hosts(monkeypatch):
    sent = []
    monkeypatch.setattr(ha, "_api", lambda method, url, profile="default", **kw: sent.append((method, url.replace(ha.DEFAULT_URLS["ha"], ""), kw.get("json"))) or {"items": []})

    def cloudx(*args):
        return CliRunner().invoke(cli, ["-o", "json", "ha", *args]).exit_code
    assert cloudx("segment", "create", "rack", "--method", "rh_priority", "--max-down", "40", "--protect-all") == 0
    assert cloudx("segment", "update", "rack", "--protect-chosen") == 0
    assert cloudx("segment", "delete", "rack") == 0
    assert cloudx("host", "set", "h1", "--segment", "rack", "--reserved") == 0
    assert cloudx("host", "set", "h1", "--no-segment", "--no-maintenance") == 0
    assert cloudx("host", "set", "h1") == 2 and cloudx("host", "set", "h1", "--segment", "a", "--no-segment") == 2
    assert sent == [
        ("post", "/segments", {"name": "rack", "recovery_method": "rh_priority", "max_down_percent": 40, "protect_all": True}),
        ("patch", "/segments/rack", {"protect_all": False}), ("delete", "/segments/rack", None),
        ("patch", "/hosts/h1", {"reserved": True, "segment": "rack"}), ("patch", "/hosts/h1", {"maintenance": False, "segment": None})]
