"""CLI and mfa_required / security keys: the enrolment login, a key-only account, and setting the flag."""
import configparser
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import auth as auth_commands  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

from tests.cli.test_auth_mfa import OK, Resp, login  # noqa: E402


class HResp(Resp):
    def __init__(self, status, body, headers):
        super().__init__(status, body)
        self.headers = headers


ENROL = Resp(201, {"token": "enrol-tok", "mfa_enrolment_required": True, "expires_in": 900, "user": {}, "project": {}})


def test_an_enrolment_login_keeps_the_token_and_says_what_to_do(monkeypatch, tmp_path):
    result, posts = login(monkeypatch, tmp_path, [ENROL])
    assert result.exit_code == 0, result.output
    assert len(posts) == 1   # no access key is asked for with this token
    creds = configparser.ConfigParser()
    creds.read(tmp_path / "creds_file")
    assert creds["default"]["token"] == "enrol-tok"
    assert "cloudx auth mfa enable" in result.output and "15 minutes" in result.output


def test_a_key_only_account_is_asked_for_a_recovery_code(monkeypatch, tmp_path):
    need = HResp(401, {"detail": "mfa_required"}, {"X-Cloudx-MFA-Methods": "webauthn,recovery"})
    result, posts = login(monkeypatch, tmp_path, [need, OK, Resp(500, {})], input="abcd-efgh\n")
    assert result.exit_code == 0, result.output
    assert "security key" in result.output and "recovery code" in result.output.lower()
    assert posts[1][1]["totp"] == "abcd-efgh"


def test_a_key_only_account_without_recovery_codes_stops(monkeypatch, tmp_path):
    need = HResp(401, {"detail": "mfa_required"}, {"X-Cloudx-MFA-Methods": "webauthn"})
    result, posts = login(monkeypatch, tmp_path, [need])
    assert result.exit_code != 0 and "dashboard" in result.output and len(posts) == 1


def run_api(monkeypatch, *args):
    calls = []

    def fake_api(method, url, profile="default", **kw):
        calls.append((method, url.split("/", 3)[-1], kw.get("json")))
        return {"id": "x", "mfa_required": True}
    monkeypatch.setattr(auth_commands, "_api", fake_api)
    return CliRunner().invoke(cli, ["auth", *args]), calls


def test_project_set_mfa_required(monkeypatch):
    result, calls = run_api(monkeypatch, "project", "set", "p1", "--mfa-required")
    assert result.exit_code == 0, result.output
    assert calls == [("put", "projects/p1", {"mfa_required": True})]
    _, calls = run_api(monkeypatch, "project", "set", "p1", "--no-mfa-required")
    assert calls == [("put", "projects/p1", {"mfa_required": False})]


def test_project_set_needs_something_to_change(monkeypatch):
    result, calls = run_api(monkeypatch, "project", "set", "p1")
    assert result.exit_code != 0 and calls == []


def test_domain_set_mfa_required(monkeypatch):
    result, calls = run_api(monkeypatch, "domain", "set", "d1", "--mfa-required")
    assert result.exit_code == 0, result.output
    assert calls == [("patch", "v3/domains/d1", {"mfa_required": True})]


def test_mfa_status_counts_the_security_keys(monkeypatch):
    monkeypatch.setattr(auth_commands, "_api", lambda *a, **kw: {"enabled": False, "recovery_codes_left": 10, "webauthn_credentials": 2})
    result = CliRunner().invoke(cli, ["auth", "mfa", "status"])
    assert result.exit_code == 0 and "2 security keys" in result.output and "10 recovery codes" in result.output
