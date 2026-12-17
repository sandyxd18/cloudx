import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

import pytest  # noqa: E402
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


@pytest.mark.parametrize("fmt", ["raw", "qcow2", "vmdk", "vdi", "vhd"])
def test_every_target_format_is_sent(monkeypatch, tmp_path, fmt):
    result, sent = upload(monkeypatch, tmp_path, "--convert-to", fmt)

    assert result.exit_code == 0, result.output
    assert sent["data"]["convert_to"] == fmt


def test_without_the_option_nothing_is_sent(monkeypatch, tmp_path):
    result, sent = upload(monkeypatch, tmp_path)

    assert result.exit_code == 0, result.output
    assert "convert_to" not in sent["data"]


def test_other_targets_are_not_offered(monkeypatch, tmp_path):
    result, _ = upload(monkeypatch, tmp_path, "--convert-to", "iso")

    assert result.exit_code != 0 and "raw" in result.output


@pytest.mark.parametrize("fmt", ["vdi", "vhd"])
def test_vdi_and_vhd_files_can_be_uploaded(monkeypatch, tmp_path, fmt):
    result, sent = upload(monkeypatch, tmp_path, "--disk-format", fmt)

    assert result.exit_code == 0, result.output
    assert sent["data"]["disk_format"] == fmt


def test_convert_asks_image_api_to_convert_a_stored_image(monkeypatch):
    calls = []
    monkeypatch.setattr(image_commands, "_api", lambda method, url, profile, **kw: calls.append((method, url, kw)) or
                        {"id": "i1", "name": "web", "status": "converting", "disk_format": "qcow2"})

    result = CliRunner().invoke(cli, ["image", "convert", "web", "--disk-format", "raw"])

    assert result.exit_code == 0, result.output
    [(method, url, kw)] = calls
    assert method == "post" and url.endswith("/images/web/convert") and kw["json"] == {"disk_format": "raw"}
    assert "converting" in result.output and "raw" in result.output


def test_convert_needs_a_known_format(monkeypatch):
    monkeypatch.setattr(image_commands, "_api", lambda *a, **k: pytest.fail("nothing is sent"))

    result = CliRunner().invoke(cli, ["image", "convert", "web", "--disk-format", "iso"])

    assert result.exit_code != 0
