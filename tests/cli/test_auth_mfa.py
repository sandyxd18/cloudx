import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import auth as auth_commands  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


class Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, str(body)
        self.ok = status < 400

    def json(self):
        return self._body


def login(monkeypatch, tmp_path, responses, *args, input=None):
    posts = []

    def fake_post(url, **kw):
        posts.append((url, kw.get("json")))
        return responses.pop(0)

    monkeypatch.setattr(auth_commands.requests, "post", fake_post)
    for name in ("CLOUDX_DIR", "CREDS_FILE", "CONFIG_FILE"):
        monkeypatch.setattr(auth_commands, name, tmp_path / name.lower() if name != "CLOUDX_DIR" else tmp_path)
    result = CliRunner().invoke(cli, ["auth", "login", "-u", "u1", "-p", "pw", *args], input=input)
    return result, posts


OK = Resp(201, {"token": "tok", "user": {}, "project": {}})
NEED = Resp(401, {"detail": "mfa_required"})


def test_login_sends_the_code_given_with_totp(monkeypatch, tmp_path):
    result, posts = login(monkeypatch, tmp_path, [OK, Resp(500, {})], "--totp", "123456")

    assert result.exit_code == 0, result.output
    assert posts[0][1]["totp"] == "123456"


def test_login_asks_for_the_code_when_the_server_says_mfa_is_required(monkeypatch, tmp_path):
    result, posts = login(monkeypatch, tmp_path, [NEED, OK, Resp(500, {})], input="654321\n")

    assert result.exit_code == 0, result.output
    assert "totp" not in posts[0][1] and posts[1][1]["totp"] == "654321"
    assert "code" in result.output.lower()


def test_login_with_a_wrong_code_fails_and_says_so(monkeypatch, tmp_path):
    result, _ = login(monkeypatch, tmp_path, [NEED, Resp(401, {"detail": "invalid mfa code"})], input="000000\n")

    assert result.exit_code != 0 and "invalid mfa code" in result.output


def test_a_user_without_mfa_is_not_asked_for_anything(monkeypatch, tmp_path):
    result, posts = login(monkeypatch, tmp_path, [OK, Resp(500, {})])

    assert result.exit_code == 0 and "totp" not in posts[0][1]


def api_calls(monkeypatch, answers):
    calls = []

    def fake_api(method, url, profile="default", **kw):
        calls.append((method, url.split("8005")[-1] if "8005" in url else url, kw.get("json")))
        return answers.pop(0) if answers else None

    monkeypatch.setattr(auth_commands, "_api", fake_api)
    return calls


def test_mfa_enable_shows_the_secret_asks_for_a_code_and_shows_the_recovery_codes(monkeypatch):
    calls = api_calls(monkeypatch, [{"secret": "JBSWY3DP", "uri": "otpauth://totp/CloudX:u1?secret=JBSWY3DP"},
                                    {"recovery_codes": ["aaaa-bbbb", "cccc-dddd"]}])

    result = CliRunner().invoke(cli, ["auth", "mfa", "enable"], input="123456\n")

    assert result.exit_code == 0, result.output
    assert "JBSWY3DP" in result.output and "otpauth://totp/CloudX:u1" in result.output
    assert "aaaa-bbbb" in result.output and "cccc-dddd" in result.output
    assert [c[0:2] for c in calls] == [("post", "/auth/mfa/totp"), ("post", "/auth/mfa/totp/confirm")]
    assert calls[1][2] == {"code": "123456"}


def test_mfa_disable_sends_the_code(monkeypatch):
    calls = api_calls(monkeypatch, [None])

    result = CliRunner().invoke(cli, ["auth", "mfa", "disable"], input="123456\n")

    assert result.exit_code == 0, result.output
    assert calls == [("post", "/auth/mfa/totp/disable", {"code": "123456"})]


def test_mfa_status_prints_whether_it_is_on(monkeypatch):
    api_calls(monkeypatch, [{"enabled": True, "recovery_codes_left": 7}])

    result = CliRunner().invoke(cli, ["auth", "mfa", "status"])

    assert result.exit_code == 0 and "7" in result.output and "on" in result.output.lower()


def test_mfa_reset_calls_the_admin_route(monkeypatch):
    calls = api_calls(monkeypatch, [None])

    result = CliRunner().invoke(cli, ["auth", "mfa", "reset", "u1"])

    assert result.exit_code == 0, result.output
    assert calls == [("delete", "/users/u1/mfa", None)]
