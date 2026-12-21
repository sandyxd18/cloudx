"""`server create` for several servers."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import compute  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

ARGS = ["server", "create", "web", "--image", "cirros", "--network", "net1"]
MADE = {"reservation_id": "r-0a1b2c3d", "servers": [
    {"id": "id-1", "name": "web-1", "status": "BUILD", "launch_index": 0},
    {"id": "id-2", "name": "web-2", "status": "BUILD", "launch_index": 1}]}


@pytest.fixture
def run(monkeypatch):
    calls = []

    def go(*args, reply=None):
        monkeypatch.setattr(compute, "_api", lambda method, url, profile, **kw: calls.append((method, url, kw)) or reply or {})
        return CliRunner().invoke(cli, list(args)), calls
    return go


@pytest.mark.parametrize("options,counts", [
    ([], {}),
    (["--count", "2"], {"min_count": 2, "max_count": 2}),
    (["--min-count", "1", "--max-count", "4"], {"min_count": 1, "max_count": 4}),
    (["--min-count", "2"], {"min_count": 2}),
])
def test_the_counts_go_into_the_request(run, options, counts):
    result, calls = run(*ARGS, *options, reply=MADE)

    assert result.exit_code == 0, result.output
    body = calls[0][2]["json"]
    assert {k: v for k, v in body.items() if k.endswith("_count")} == counts


def test_every_server_made_is_shown(run):
    result, _ = run(*ARGS, "--count", "2", reply=MADE)

    for text in ("web-1", "id-1", "web-2", "id-2", "r-0a1b2c3d"):
        assert text in result.output


def test_count_does_not_go_with_min_or_max(run):
    result, calls = run(*ARGS, "--count", "2", "--max-count", "3")

    assert result.exit_code == 2 and "--count" in result.output and calls == []


def test_the_cli_waits_longer_for_several_servers(run):
    """They are made one after another, about 2 s each: 20 of them take longer than the usual 30 s."""
    one, several = run(*ARGS, reply=MADE)[1][0][2], run(*ARGS, "--max-count", "20", reply=MADE)[1][-1][2]

    assert one.get("timeout", 30) == 30 and several["timeout"] == 300


def test_the_timeout_reaches_the_request(monkeypatch):
    from cloudx_cli import common

    seen = []
    monkeypatch.setattr(common, "_headers", lambda profile: {})
    reply = type("R", (), {"status_code": 200, "ok": True, "json": lambda self: {}})()
    monkeypatch.setattr(common.requests, "post", lambda url, **kw: seen.append(kw["timeout"]) or reply)
    common._api("post", "http://x/servers", json={})
    common._api("post", "http://x/servers", json={}, timeout=300)

    assert seen == [30, 300]
