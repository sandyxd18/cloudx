"""CLI SSO: auth login --sso (device code, polling, token saved without an access key) and auth idp commands."""
import configparser
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import auth as auth_commands  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402

from tests.cli.test_auth_mfa import Resp  # noqa: E402


def sso_login(monkeypatch, tmp_path, responses, *args):
    posts, sleeps = [], []

    def fake_post(url, **kw):
        posts.append((url, kw.get("json")))
        return responses.pop(0)

    monkeypatch.setattr(auth_commands.requests, "post", fake_post)
    monkeypatch.setattr(auth_commands.time, "sleep", sleeps.append)
    for name in ("CLOUDX_DIR", "CREDS_FILE", "CONFIG_FILE"):
        monkeypatch.setattr(auth_commands, name, tmp_path / name.lower() if name != "CLOUDX_DIR" else tmp_path)
    result = CliRunner().invoke(cli, ["auth", "login", "--sso", "kc", *args])
    return result, posts, sleeps


START = Resp(200, {"request_id": "r1", "user_code": "ABCD-0001", "verification_uri": "https://idp/device",
                   "verification_uri_complete": "https://idp/device?user_code=ABCD-0001", "interval": 5, "expires_in": 600})
PENDING = Resp(400, {"detail": "authorization_pending"})
DONE = Resp(201, {"token": "sso-tok", "user": {"username": "alice"}, "project": {"name": "p-one"}})


def test_sso_login_shows_the_code_polls_and_saves_the_token(monkeypatch, tmp_path):
    result, posts, sleeps = sso_login(monkeypatch, tmp_path, [START, PENDING, Resp(400, {"detail": "slow_down"}), DONE], "--project", "p-one")
    assert result.exit_code == 0, result.output
    assert "ABCD-0001" in result.output and "https://idp/device?user_code=ABCD-0001" in result.output
    assert posts[0][0].endswith("/auth/sso/kc/device") and posts[0][1] == {"project": "p-one"}
    assert all(p[0].endswith("/auth/sso/device/token") and p[1] == {"request_id": "r1"} for p in posts[1:])
    assert sleeps == [5, 5, 10]   # slow_down adds 5 seconds
    creds = configparser.ConfigParser()
    creds.read(tmp_path / "creds_file")
    assert creds["default"]["token"] == "sso-tok" and "access_key_id" not in creds["default"]
    assert "alice" in result.output


def test_sso_login_stops_on_a_final_error(monkeypatch, tmp_path):
    result, posts, _ = sso_login(monkeypatch, tmp_path, [START, Resp(400, {"detail": "access_denied"})])
    assert result.exit_code != 0 and "access_denied" in result.output and len(posts) == 2


def test_sso_login_stops_when_the_code_expires(monkeypatch, tmp_path):
    short = Resp(200, {**START.json(), "expires_in": 9})
    result, posts, sleeps = sso_login(monkeypatch, tmp_path, [short, PENDING, PENDING, PENDING])
    assert result.exit_code != 0 and "expired" in result.output.lower() and sum(sleeps) <= 10


def test_sso_and_a_password_do_not_mix(monkeypatch, tmp_path):
    result = CliRunner().invoke(cli, ["auth", "login", "--sso", "kc", "-p", "pw"])
    assert result.exit_code == 2


def run_api(monkeypatch, *args):
    calls = []

    def fake_api(method, url, profile="default", **kw):
        calls.append((method, url.split("/", 3)[-1], kw.get("json")))
        return {"items": [{"id": "i1", "name": "kc", "domain_id": "default", "issuer": "https://idp", "enabled": True,
                           "mfa_trusted": False, "group": "g", "project_id": "p1", "role": "member"}]}
    monkeypatch.setattr(auth_commands, "_api", fake_api)
    return CliRunner().invoke(cli, ["auth", *args]), calls


def test_idp_create_sends_the_secret_and_the_redirects(monkeypatch):
    result, calls = run_api(monkeypatch, "idp", "create", "kc", "--domain", "default", "--issuer", "https://idp/realms/x",
                            "--client-id", "cloudx", "--client-secret", "s3", "--redirect-uri", "https://c/cb",
                            "--redirect-uri", "https://d/cb", "--mfa-trusted")
    assert result.exit_code == 0, result.output
    method, path, body = calls[0]
    assert (method, path) == ("post", "identity-providers")
    assert body["client_secret"] == "s3" and body["redirect_uris"] == ["https://c/cb", "https://d/cb"] and body["mfa_trusted"] is True
    assert body["name"] == "kc" and body["domain"] == "default" and "discovery_url" not in body


def test_idp_set_list_delete_and_mappings(monkeypatch):
    _, calls = run_api(monkeypatch, "idp", "set", "kc", "--disable", "--no-mfa-trusted")
    assert calls == [("patch", "identity-providers/kc", {"enabled": False, "mfa_trusted": False})]
    result, calls = run_api(monkeypatch, "idp", "list")
    assert result.exit_code == 0 and calls[0][:2] == ("get", "identity-providers") and "kc" in result.output
    _, calls = run_api(monkeypatch, "idp", "delete", "kc")
    assert calls == [("delete", "identity-providers/kc", None)]
    _, calls = run_api(monkeypatch, "idp", "mapping", "add", "kc", "--group", "team-a", "--project", "p-one", "--role", "reader")
    assert calls == [("post", "identity-providers/kc/mappings", {"group": "team-a", "project": "p-one", "role": "reader"})]
    result, _ = run_api(monkeypatch, "idp", "mapping", "add", "kc", "--group", "g", "--project", "p", "--role", "admin")
    assert result.exit_code == 2
    _, calls = run_api(monkeypatch, "idp", "mapping", "remove", "kc", "m1")
    assert calls == [("delete", "identity-providers/kc/mappings/m1", None)]
    result, calls = run_api(monkeypatch, "idp", "mapping", "list", "kc")
    assert result.exit_code == 0 and calls[0][:2] == ("get", "identity-providers/kc/mappings")


def test_idp_create_saml_sends_the_metadata_url_and_no_secret(monkeypatch):
    result, calls = run_api(monkeypatch, "idp", "create", "ks", "--protocol", "saml", "--domain", "default",
                            "--issuer", "https://idp/realms/x", "--metadata-url", "https://idp/realms/x/protocol/saml/descriptor",
                            "--client-id", "https://cloud.example/saml", "--redirect-uri", "https://c/api/auth/session/sso/saml/acs")
    assert result.exit_code == 0, result.output
    body = calls[0][2]
    assert body["protocol"] == "saml" and body["metadata_url"] == "https://idp/realms/x/protocol/saml/descriptor"
    assert "client_secret" not in body and "Client secret" not in result.output


def test_idp_create_oidc_asks_for_the_secret_when_not_given(monkeypatch):
    def run(*extra, input=None):
        calls = []
        monkeypatch.setattr(auth_commands, "_api", lambda m, u, profile="default", **kw: calls.append(kw.get("json")) or {})
        result = CliRunner().invoke(cli, ["auth", "idp", "create", "kc", "--domain", "default", "--issuer", "https://idp",
                                          "--client-id", "c", "--redirect-uri", "https://c/cb", *extra], input=input)
        return result, calls
    result, calls = run(input="typed-secret\n")
    assert result.exit_code == 0, result.output
    assert calls[0]["client_secret"] == "typed-secret" and calls[0]["protocol"] == "oidc"
    result, _ = run("--metadata-url", "https://idp/md", "--client-secret", "s")
    assert result.exit_code == 2


def test_idp_set_metadata_url(monkeypatch):
    _, calls = run_api(monkeypatch, "idp", "set", "ks", "--metadata-url", "https://idp/md2")
    assert calls == [("patch", "identity-providers/ks", {"metadata_url": "https://idp/md2"})]
