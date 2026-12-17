import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import storage  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


def test_upload_image_posts_the_image_name_and_visibility(monkeypatch):
    calls = []
    monkeypatch.setattr(storage, "_api", lambda method, url, profile="default", **kw: calls.append((method, url, kw.get("json"))) or
                        {"id": "snap-1", "name": "web-root", "status": "creating"})
    monkeypatch.setattr(storage, "DEFAULT_URLS", {"volume": "http://volume.test:8004"})

    res = CliRunner().invoke(cli, ["volume", "upload-image", "data1", "--name", "web", "--visibility", "public"])

    assert res.exit_code == 0, res.output
    assert calls == [("post", "http://volume.test:8004/volumes/data1/upload-image", {"image_name": "web", "visibility": "public"})]
    assert "web" in res.output and "image show" in res.output
