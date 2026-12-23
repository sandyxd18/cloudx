import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import observability as obs  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


@pytest.mark.parametrize("args, path, params", [
    (["metric-list", "--type", "cpu_percent", "--instance", "s1"], "metrics", {"metric_type": "cpu_percent", "resource_id": "s1", "limit": 50}),
    (["stats", "--resource-type", "volume", "--hours", "24"], "stats", {"resource_type": "volume", "hours": 24}),
    (["series", "lb_requests", "--resource", "l1", "--project", "p"], "series",
     {"metric_type": "lb_requests", "resource_id": "l1", "project_id": "p", "hours": 1, "granularity": "auto"}),
    (["metric-type-list"], "metric-types", {}),
])
def test_what_is_asked(monkeypatch, args, path, params):
    calls = []
    monkeypatch.setattr(obs, "_api", lambda method, url, profile="default", **kw: calls.append((method, url, kw["params"])) or [])
    res = CliRunner().invoke(cli, ["telemetry", *args])
    assert res.exit_code == 0, res.output
    assert calls == [("get", f"{obs.DEFAULT_URLS['telemetry']}/telemetry/{path}", params)]
