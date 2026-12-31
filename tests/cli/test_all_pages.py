"""Lists that the API gives page by page are shown whole: users, projects and what the key manager has ended at the first 100."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import auth, key_manager  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

LISTS = [(auth, ("auth", "user", "list"), "/users"), (auth, ("auth", "project", "list"), "/projects"), (key_manager, ("secret", "list"), "/secrets"),
         (key_manager, ("secret-container", "list"), "/containers"), (key_manager, ("order", "list"), "/orders")]


def serve(monkeypatch, module, total):
    asked, rows = [], [{"id": f"x{i}"} for i in range(total)]

    def api(method, url, profile="default", params=None, **kw):
        params = params or {}
        asked.append((method, url.rsplit("/", 1)[1], params))
        start = params.get("offset", 0) if module is key_manager else next((i + 1 for i, r in enumerate(rows) if r["id"] == params.get("marker")), 0)
        got = rows[start:start + params.get("limit", 100)]
        return got if module is key_manager else {"items": got}
    monkeypatch.setattr(module, "_api", api)
    return asked


@pytest.mark.parametrize("module, args, path", LISTS, ids=[" ".join(x[1]) for x in LISTS])
@pytest.mark.parametrize("total, requests", [(0, 1), (3, 1), (200, 2), (450, 3)])
def test_every_page_is_read(monkeypatch, module, args, path, total, requests):
    asked = serve(monkeypatch, module, total)
    r = CliRunner().invoke(cli, ["--output", "json", *args])
    assert r.exit_code == 0, r.output
    assert [x["id"] for x in json.loads(r.output)] == [f"x{i}" for i in range(total)]
    assert len(asked) == requests and all(a[:2] == ("get", path[1:]) for a in asked)


def test_a_limit_that_somebody_gives_is_kept(monkeypatch):
    asked = serve(monkeypatch, key_manager, 450)
    r = CliRunner().invoke(cli, ["--output", "json", "secret", "list", "--limit", "5", "--offset", "10", "--name", "n"])
    assert [x["id"] for x in json.loads(r.output)] == ["x10", "x11", "x12", "x13", "x14"]
    assert asked == [("get", "secrets", {"name": "n", "limit": 5, "offset": 10})]
