"""`cloudx auth project policy list|set|unset`: per-project policy rules."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import auth as auth_commands  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


def run(monkeypatch, *args, answer=None):
    calls = []

    def fake_api(method, url, profile="default", **kw):
        calls.append((method, url.split("/", 3)[-1], kw.get("json")))
        return answer
    monkeypatch.setattr(auth_commands, "_api", fake_api)
    return CliRunner().invoke(cli, ["auth", "project", "policy", *args]), calls


def test_set(monkeypatch):
    result, calls = run(monkeypatch, "set", "p1", "compute:server:create", "role:admin",
                        answer={"project_id": "p1", "action": "compute:server:create", "rule": "role:admin"})
    assert result.exit_code == 0, result.output
    assert calls == [("put", "projects/p1/policy/compute:server:create", {"rule": "role:admin"})]
    assert "compute:server:create" in result.output


def test_unset(monkeypatch):
    result, calls = run(monkeypatch, "unset", "p1", "compute:server:create")
    assert result.exit_code == 0, result.output
    assert calls == [("delete", "projects/p1/policy/compute:server:create", None)]


def test_list(monkeypatch):
    result, calls = run(monkeypatch, "list", "p1", answer={"project_id": "p1", "rules": {"compute:server:create": "!"}})
    assert result.exit_code == 0, result.output
    assert calls == [("get", "projects/p1/policy", None)]
    assert "compute:server:create" in result.output and "!" in result.output
