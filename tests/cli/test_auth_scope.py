"""`cloudx auth login --scope` and CLOUDX_SCOPE: domain- or system-scoped tokens from the CLI."""
import configparser
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from cloudx_cli import common  # noqa: E402

from tests.cli.test_auth_mfa import OK, Resp, login  # noqa: E402


@pytest.mark.parametrize("value,body", [("domain:d1", {"domain": "d1"}), ("system", {"system": True}),
                                        ("project:p1", {"project": "p1"})])
def test_scope_values(value, body):
    assert common.scope_body(value) == body


@pytest.mark.parametrize("value", ["domain", "domain:", "galaxy:x", "System"])
def test_bad_scope_values(value):
    with pytest.raises(ValueError):
        common.scope_body(value)


def test_login_with_a_domain_scope_keeps_the_token(monkeypatch, tmp_path):
    result, posts = login(monkeypatch, tmp_path, [OK], "--scope", "domain:d1")
    assert result.exit_code == 0, result.output
    assert posts == [(posts[0][0], {"username": "u1", "password": "pw", "scope": {"domain": "d1"}})]   # no access key
    creds = configparser.ConfigParser()
    creds.read(tmp_path / "creds_file")
    assert creds["default"]["token"] == "tok" and "access_key_id" not in creds["default"]


def test_login_with_a_bad_scope_sends_nothing(monkeypatch, tmp_path):
    result, posts = login(monkeypatch, tmp_path, [], "--scope", "domain")
    assert result.exit_code != 0 and posts == [] and "scope" in result.output


def test_password_login_from_the_environment_sends_the_scope(monkeypatch):
    sent = []
    monkeypatch.setattr(common.requests, "post", lambda url, **kw: sent.append(kw["json"]) or Resp(201, {"token": "t"}))
    monkeypatch.setattr(common, "_remember_login_catalog", lambda r: None)
    for k, v in {"CLOUDX_USERNAME": "u", "CLOUDX_PASSWORD": "pw", "CLOUDX_SCOPE": "domain:d1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("CLOUDX_TOKEN", raising=False)
    assert common._get_token() == "t"
    assert sent[0]["scope"] == {"domain": "d1"}
