"""CLI for signed images: properties at upload and later, a certificate secret from a PEM file, and the certificates a
server trusts for its image."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import compute, key_manager  # noqa: E402
from cloudx_cli.commands import image as image_commands  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402
from tests.cli.test_image_upload_convert import upload  # noqa: E402


@pytest.fixture
def api(monkeypatch):
    calls = []

    def fake(method, url, profile, **kw):
        calls.append((method, url, kw.get("json")))
        return {"id": "x", "name": "n"}

    for module in (compute, key_manager, image_commands):
        monkeypatch.setattr(module, "_api", fake)
    return calls


def test_upload_sends_the_properties_as_one_json_object(monkeypatch, tmp_path):
    result, sent = upload(monkeypatch, tmp_path, "--property", "img_signature=c2ln", "--property", "os_distro=cirros=1")

    assert result.exit_code == 0, result.output
    assert json.loads(sent["data"]["properties"]) == {"img_signature": "c2ln", "os_distro": "cirros=1"}


def test_upload_without_properties_sends_none(monkeypatch, tmp_path):
    result, sent = upload(monkeypatch, tmp_path)

    assert "properties" not in sent["data"]


def test_a_property_needs_a_key_and_a_value(monkeypatch, tmp_path):
    result, _ = upload(monkeypatch, tmp_path, "--property", "novalue")

    assert result.exit_code != 0 and "KEY=VALUE" in result.output


def test_image_set_changes_and_removes_properties(api):
    result = CliRunner().invoke(cli, ["image", "set", "cirros", "--property", "img_signature_hash_method=SHA-256",
                                      "--unset", "os_distro"])

    assert result.exit_code == 0, result.output
    assert api == [("patch", api[0][1], {"properties": {"img_signature_hash_method": "SHA-256", "os_distro": None}})]
    assert api[0][1].endswith("/images/cirros")


def test_image_set_needs_something_to_do(api):
    result = CliRunner().invoke(cli, ["image", "set", "cirros"])

    assert result.exit_code != 0 and api == []


def test_secret_create_reads_the_payload_from_a_file(api, tmp_path):
    pem = tmp_path / "cert.pem"
    pem.write_text("-----BEGIN CERTIFICATE-----\nabc\n-----END CERTIFICATE-----\n")

    result = CliRunner().invoke(cli, ["secret", "create", "signer", "--type", "certificate", "--payload-file", str(pem)])

    assert result.exit_code == 0, result.output
    assert api[0][2]["payload"] == pem.read_text() and api[0][2]["secret_type"] == "certificate"


def test_secret_create_needs_exactly_one_payload(api, tmp_path):
    pem = tmp_path / "c.pem"
    pem.write_text("x")
    both = CliRunner().invoke(cli, ["secret", "create", "s", "--payload", "a", "--payload-file", str(pem)])
    none = CliRunner().invoke(cli, ["secret", "create", "s"])

    assert both.exit_code != 0 and none.exit_code != 0 and api == []


def test_server_create_sends_the_trusted_certificates(api):
    result = CliRunner().invoke(cli, ["server", "create", "web", "--image", "cirros", "--network", "net1",
                                      "--trusted-image-certificate", "root", "--trusted-image-certificate", "mid"])

    assert result.exit_code == 0, result.output
    assert api[0][2]["trusted_image_certificates"] == ["root", "mid"]


def test_server_create_without_them_sends_none(api):
    CliRunner().invoke(cli, ["server", "create", "web", "--image", "cirros", "--network", "net1"])

    assert "trusted_image_certificates" not in api[0][2]


def test_server_rebuild_sends_them_too(api):
    result = CliRunner().invoke(cli, ["server", "rebuild", "web", "--image", "cirros", "--trusted-image-certificate", "root"])

    assert result.exit_code == 0, result.output
    assert api[0][2] == {"image": "cirros", "trusted_image_certificates": ["root"]}


def test_server_rebuild_can_drop_the_list(api):
    result = CliRunner().invoke(cli, ["server", "rebuild", "web", "--image", "cirros", "--no-trusted-image-certificates"])

    assert result.exit_code == 0, result.output
    assert api[0][2] == {"image": "cirros", "trusted_image_certificates": None}


def test_server_rebuild_refuses_both_a_list_and_no_list(api):
    result = CliRunner().invoke(cli, ["server", "rebuild", "web", "--image", "cirros", "--trusted-image-certificate", "root",
                                      "--no-trusted-image-certificates"])

    assert result.exit_code != 0 and not api
