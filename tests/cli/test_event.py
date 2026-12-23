import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import observability as obs  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


@pytest.mark.parametrize("args, params", [
    ([], {"limit": 50}),
    (["--type", "volume.*", "--type", "server.update", "--limit", "5"], {"event_type": ["volume.*", "server.update"], "limit": 5}),
    (["--resource-type", "server", "--resource-id", "s1", "--project", "p1", "--user", "u1", "--source", "user", "--since", "2026-12-01T00:00:00Z",
      "--until", "2026-12-02T00:00:00Z", "--marker", "7"],
     {"resource_type": "server", "resource_id": "s1", "project_id": "p1", "user_id": "u1", "source": "user", "since": "2026-12-01T00:00:00Z",
      "until": "2026-12-02T00:00:00Z", "marker": 7, "limit": 50}),
])
def test_log_list_passes_the_filters(monkeypatch, args, params):
    calls = []
    monkeypatch.setattr(obs, "_api", lambda method, url, profile="default", **kw: calls.append((method, url, kw)) or [])
    res = CliRunner().invoke(cli, ["event", "log-list", *args])
    assert res.exit_code == 0, res.output
    assert calls == [("get", f"{obs.DEFAULT_URLS['event']}/events/logs", {"params": params})]


def test_log_show(monkeypatch):
    monkeypatch.setattr(obs, "_api", lambda method, url, profile="default", **kw: {"id": 7, "url": url})
    res = CliRunner().invoke(cli, ["-o", "json", "event", "log-show", "7"])
    assert "/events/logs/7" in res.output
