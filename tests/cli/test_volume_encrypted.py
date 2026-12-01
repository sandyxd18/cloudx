import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import storage  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


def _capture(monkeypatch, reply=None):
    calls = []
    monkeypatch.setattr(storage, "_api", lambda method, url, profile="default", **kw: calls.append((method, url, kw.get("json"))) or (reply or {}))
    monkeypatch.setattr(storage, "DEFAULT_URLS", {"volume": "http://volume.test:8002"})
    return calls


def test_volume_create_sends_encrypted_only_when_asked(monkeypatch):
    calls = _capture(monkeypatch)
    assert CliRunner().invoke(cli, ["volume", "create", "plain", "--size", "5"]).exit_code == 0
    res = CliRunner().invoke(cli, ["volume", "create", "secret", "--size", "5", "--encrypted"])
    assert res.exit_code == 0, res.output
    assert calls[0][2] == {"name": "plain", "size": 5}
    assert calls[1][2] == {"name": "secret", "size": 5, "encrypted": True}


def test_volume_list_shows_the_encrypted_column(monkeypatch):
    _capture(monkeypatch, {"items": [{"id": "v1", "name": "secret", "size": 5, "status": "available", "encrypted": True}]})
    res = CliRunner().invoke(cli, ["volume", "list"])
    assert res.exit_code == 0, res.output
    assert "encrypted" in res.output.lower()
