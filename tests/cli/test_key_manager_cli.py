"""CLI of key-manager: secrets with expiry, metadata and a payload that comes later; orders; containers with named references."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import key_manager  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

BASE = key_manager.DEFAULT_URLS["key-manager"]


@pytest.fixture
def api(monkeypatch):
    calls = []

    def fake(method, url, profile="default", **kw):
        calls.append((method, url, kw.get("json"), kw.get("params")))
        if method == "get" and url in (f"{BASE}/secrets", f"{BASE}/orders", f"{BASE}/containers"):
            return []
        return {"id": "sec-1", "name": "n"}

    monkeypatch.setattr(key_manager, "_api", fake)
    return calls


def run(*args):
    result = CliRunner().invoke(cli, list(args))
    assert result.exit_code == 0, result.output
    return result


def test_a_secret_can_be_made_without_a_payload_and_with_expiry_and_metadata(api):
    run("secret", "create", "later", "--expiration", "2031-01-01T00:00:00Z", "--metadata", "team=a", "--metadata", "env=x=y")

    method, url, body, _ = api[0]
    assert (method, url) == ("post", f"{BASE}/secrets")
    assert "payload" not in body and body["expiration"] == "2031-01-01T00:00:00Z"
    assert body["metadata"] == {"team": "a", "env": "x=y"}


def test_both_a_payload_and_a_file_are_still_refused(api, tmp_path):
    f = tmp_path / "p"
    f.write_text("x")
    result = CliRunner().invoke(cli, ["secret", "create", "n", "--payload", "a", "--payload-file", str(f)])
    assert result.exit_code != 0 and api == []


def test_binary_payloads_go_as_base64(api, tmp_path):
    f = tmp_path / "key.bin"
    f.write_bytes(b"\x00\xff")

    run("secret", "create", "bin", "--payload-file", str(f), "--binary")

    body = api[0][2]
    assert body["payload"] == "AP8=" and body["payload_content_encoding"] == "base64"
    assert body["payload_content_type"] == "application/octet-stream"


def test_put_gives_the_payload_of_a_deferred_secret(api):
    run("secret", "put", "sec-1", "--payload", "now")

    assert api[0][:3] == ("put", f"{BASE}/secrets/sec-1", {"payload": "now"})


def test_the_list_filters(api):
    run("secret", "list", "--name", "n", "--type", "opaque", "--limit", "5", "--offset", "10")

    assert api[0][3] == {"name": "n", "secret_type": "opaque", "limit": 5, "offset": 10}


def test_payload_prints_the_raw_bytes_or_writes_a_file(monkeypatch, tmp_path):
    class Resp:
        ok, status_code, content, text = True, 200, b"\x00raw", ""

    seen = {}
    monkeypatch.setattr(key_manager, "_headers", lambda profile: {})
    monkeypatch.setattr(key_manager.requests, "get", lambda url, **kw: seen.update(url=url) or Resp())
    out = tmp_path / "out"

    run("secret", "payload", "sec-1", "--out", str(out))

    assert seen["url"] == f"{BASE}/secrets/sec-1/payload" and out.read_bytes() == b"\x00raw"


def test_metadata_commands(api):
    run("secret", "metadata", "list", "sec-1")
    run("secret", "metadata", "set", "sec-1", "team", "b")
    run("secret", "metadata", "delete", "sec-1", "team")

    assert [(m, u.removeprefix(BASE)) for m, u, *_ in api] == [
        ("get", "/secrets/sec-1/metadata"), ("put", "/secrets/sec-1/metadata/team"), ("delete", "/secrets/sec-1/metadata/team")]
    assert api[1][2] == {"value": "b"}


def test_orders(api):
    run("order", "create-key", "--name", "disk", "--bit-length", "128")
    run("order", "create-asymmetric", "--name", "pair", "--bit-length", "3072", "--pass-phrase", "pw")
    run("order", "list")
    run("order", "show", "ord-1")
    run("order", "delete", "ord-1")

    assert api[0][:3] == ("post", f"{BASE}/orders", {"type": "key", "meta": {"name": "disk", "algorithm": "aes", "bit_length": 128}})
    assert api[1][2] == {"type": "asymmetric", "meta": {"name": "pair", "algorithm": "rsa", "bit_length": 3072, "pass_phrase": "pw"}}
    assert [(m, u.removeprefix(BASE)) for m, u, *_ in api[2:]] == [("get", "/orders"), ("get", "/orders/ord-1"), ("delete", "/orders/ord-1")]


def test_a_container_takes_named_references(api):
    run("secret-container", "create", "bundle", "--type", "rsa", "--secret", "public_key=sec-1", "--secret", "private_key=sec-2")
    run("secret-container", "create", "old", "--secret", "sec-3")

    assert api[0][2]["secret_refs"] == [{"name": "public_key", "secret_id": "sec-1"}, {"name": "private_key", "secret_id": "sec-2"}]
    assert api[1][2]["secret_refs"] == ["sec-3"]


def test_acl_commands_for_secrets_and_containers(api):
    run("secret", "acl", "show", "sec-1")
    run("secret", "acl", "set", "sec-1", "--user", "u3", "--user", "u4", "--no-project-access")
    run("secret", "acl", "set", "sec-1")
    run("secret", "acl", "delete", "sec-1")
    run("secret-container", "acl", "show", "ctr-1")
    run("secret-container", "acl", "set", "ctr-1", "--user", "u2")
    run("secret-container", "acl", "delete", "ctr-1")

    assert [(m, u.removeprefix(BASE)) for m, u, *_ in api] == [
        ("get", "/secrets/sec-1/acl"), ("put", "/secrets/sec-1/acl"), ("put", "/secrets/sec-1/acl"), ("delete", "/secrets/sec-1/acl"),
        ("get", "/containers/ctr-1/acl"), ("put", "/containers/ctr-1/acl"), ("delete", "/containers/ctr-1/acl")]
    assert api[1][2] == {"read": {"users": ["u3", "u4"], "project-access": False}}
    assert api[2][2] == {"read": {"users": [], "project-access": True}}   # set replaces: no option = the default again
    assert api[5][2] == {"read": {"users": ["u2"], "project-access": True}}


def test_consumer_commands(api):
    use = ["--service", "block-store", "--resource-type", "volume", "--resource-id", "vol-1"]
    run("secret", "consumer", "add", "sec-1", *use, "--resource-url", "http://x/v")
    run("secret", "consumer", "list", "sec-1")
    run("secret", "consumer", "remove", "sec-1", *use)
    run("secret-container", "consumer", "add", "ctr-1", *use)

    assert [(m, u.removeprefix(BASE)) for m, u, *_ in api] == [
        ("post", "/secrets/sec-1/consumers"), ("get", "/secrets/sec-1/consumers"), ("delete", "/secrets/sec-1/consumers"),
        ("post", "/containers/ctr-1/consumers")]
    assert api[0][2] == {"service": "block-store", "resource_type": "volume", "resource_id": "vol-1", "resource_url": "http://x/v"}
    assert api[2][2] == {"service": "block-store", "resource_type": "volume", "resource_id": "vol-1"}
    assert api[3][2] == {"service": "block-store", "resource_type": "volume", "resource_id": "vol-1"}


def test_delete_can_force(api):
    run("secret", "delete", "sec-1")
    run("secret", "delete", "sec-1", "--force")
    run("secret-container", "delete", "ctr-1", "--force")

    assert [(m, u.removeprefix(BASE), p) for m, u, _, p in api] == [
        ("delete", "/secrets/sec-1", None), ("delete", "/secrets/sec-1", {"force": "true"}), ("delete", "/containers/ctr-1", {"force": "true"})]
