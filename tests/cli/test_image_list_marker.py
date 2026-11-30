import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import image as image_commands  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

ITEMS = [{"id": "i1", "name": "a", "status": "ACTIVE", "visibility": "public", "disk_format": "raw", "size": 1}]


def run(monkeypatch, response, args):
    urls = []

    def fake_api(method, url, profile="default", **kw):
        urls.append(url)
        return response

    monkeypatch.setattr(image_commands, "_api", fake_api)
    return CliRunner().invoke(cli, ["image", "list", *args]), urls


def test_marker_goes_to_the_api_with_the_limit(monkeypatch):
    res, urls = run(monkeypatch, {"items": ITEMS}, ["--limit", "2", "--marker", "abc-123"])

    assert res.exit_code == 0, res.output
    assert "limit=2" in urls[0] and "marker=abc-123" in urls[0]


def test_no_marker_is_sent_when_none_is_given(monkeypatch):
    res, urls = run(monkeypatch, {"items": ITEMS}, [])

    assert res.exit_code == 0, res.output
    assert "marker" not in urls[0]


def test_next_marker_is_offered_as_the_command_for_the_next_page(monkeypatch):
    res, _ = run(monkeypatch, {"items": ITEMS, "next_marker": "i1"}, ["--limit", "1"])

    assert res.exit_code == 0, res.output
    assert "--marker i1" in res.output


def test_no_hint_when_the_list_is_complete(monkeypatch):
    res, _ = run(monkeypatch, {"items": ITEMS}, [])

    assert res.exit_code == 0, res.output
    assert "--marker" not in res.output
