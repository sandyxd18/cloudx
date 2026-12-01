import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import image as image_commands  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


def upload(monkeypatch, tmp_path, *extra):
    sent = {}

    class Response:
        ok = True

        def json(self):
            return {"id": "i1", "name": "n", "status": "ACTIVE"}

    def fake_post(url, **kw):
        sent.update(kw)
        return Response()

    monkeypatch.setattr(image_commands, "_get_token", lambda profile: "tok")
    monkeypatch.setattr(image_commands.requests, "post", fake_post)
    disk = tmp_path / "d.qcow2"
    disk.write_bytes(b"x")
    result = CliRunner().invoke(cli, ["image", "upload", "n", "--file", str(disk), *extra])
    return result, sent


def test_convert_to_raw_is_sent_with_a_timeout_long_enough_for_the_conversion(monkeypatch, tmp_path):
    result, sent = upload(monkeypatch, tmp_path, "--convert-to", "raw")

    assert result.exit_code == 0, result.output
    assert sent["data"]["convert_to"] == "raw"
    assert sent["timeout"] >= 1800


def test_without_the_option_nothing_is_sent(monkeypatch, tmp_path):
    result, sent = upload(monkeypatch, tmp_path)

    assert result.exit_code == 0, result.output
    assert "convert_to" not in sent["data"]


def test_other_targets_are_not_offered(monkeypatch, tmp_path):
    result, _ = upload(monkeypatch, tmp_path, "--convert-to", "vmdk")

    assert result.exit_code != 0 and "raw" in result.output
