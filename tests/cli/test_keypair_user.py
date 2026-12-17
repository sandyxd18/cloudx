"""Keypairs belong to a user; an admin names the user with --user (and --project when making one for them)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import compute  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


@pytest.fixture
def calls(monkeypatch):
    seen = []
    monkeypatch.setattr(compute, "_api", lambda method, url, profile="default", **kw: seen.append((method, url, kw.get("json"), kw.get("params")))
                        or {"items": [], "name": "deploy"})
    monkeypatch.setattr(compute, "DEFAULT_URLS", {"compute": "http://compute.test"})
    return seen


@pytest.mark.parametrize("args,method,url", [
    (["list"], "get", "http://compute.test/keypairs"),
    (["show", "deploy"], "get", "http://compute.test/keypairs/deploy"),
    (["delete", "deploy"], "delete", "http://compute.test/keypairs/deploy"),
])
def test_user_is_sent_as_a_query_parameter(calls, args, method, url):
    res = CliRunner().invoke(cli, ["keypair", *args, "--user", "u1"])

    assert res.exit_code == 0, res.output
    assert calls == [(method, url, None, {"user_id": "u1"})]


def test_without_user_no_parameter_is_sent(calls):
    assert CliRunner().invoke(cli, ["keypair", "list"]).exit_code == 0
    assert calls == [("get", "http://compute.test/keypairs", None, None)]


def test_import_for_a_user_in_a_project(calls, tmp_path):
    key = tmp_path / "k.pub"
    key.write_text("ssh-ed25519 AAAA x@y\n")

    res = CliRunner().invoke(cli, ["keypair", "import", "deploy", "--public-key-file", str(key), "--user", "u1", "--project", "p1"])

    assert res.exit_code == 0, res.output
    assert calls == [("post", "http://compute.test/keypairs/import",
                      {"name": "deploy", "public_key": "ssh-ed25519 AAAA x@y", "user_id": "u1", "project_id": "p1"}, None)]
