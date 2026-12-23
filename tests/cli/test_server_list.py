import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import compute  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


@pytest.mark.parametrize("total, requests", [(0, 1), (3, 1), (200, 2), (450, 3)])
def test_every_page_is_listed(monkeypatch, total, requests):
    calls = []

    def fake(method, url, profile="default", params=None):
        calls.append(params)
        start = int(params["marker"]) + 1 if "marker" in params else 0
        return {"items": [{"id": str(i)} for i in range(start, min(total, start + params["limit"]))]}
    monkeypatch.setattr(compute, "_api", fake)
    res = CliRunner().invoke(cli, ["-o", "json", "server", "list"])
    assert [s["id"] for s in json.loads(res.output)] == [str(i) for i in range(total)]
    assert len(calls) == requests
