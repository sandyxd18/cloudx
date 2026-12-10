"""token_format = fernet: auth-api issues Fernet tokens; JWTs issued before the switch stay valid until they expire."""
import pytest
from fastapi.testclient import TestClient
from shared import auth_middleware, fernet_tokens

from tests.auth.test_trusts import auth, login, make_trust, redeem  # noqa: F401


@pytest.fixture
def fernet(auth, monkeypatch, tmp_path):  # noqa: F811
    repo = tmp_path / "keys"
    fernet_tokens.setup(repo)
    monkeypatch.setenv("AUTH_FERNET_KEY_REPOSITORY", str(repo))
    monkeypatch.setenv("AUTH_TOKEN_FORMAT", "fernet")
    return auth


def test_login_issues_a_fernet_token_that_validates(fernet):
    h = login(fernet, "u1")
    assert fernet_tokens.is_fernet(h["X-Auth-Token"])
    r = fernet.client.get("/auth/tokens/validate", headers=h)
    assert r.status_code == 200 and r.json()["sub"] == "u1" and r.json()["project_id"] == "p1"


def test_a_jwt_from_before_the_switch_still_works(auth, monkeypatch, tmp_path):  # noqa: F811
    old = login(auth, "u1")
    repo = tmp_path / "keys"
    fernet_tokens.setup(repo)
    monkeypatch.setenv("AUTH_FERNET_KEY_REPOSITORY", str(repo))
    monkeypatch.setenv("AUTH_TOKEN_FORMAT", "fernet")
    assert not fernet_tokens.is_fernet(old["X-Auth-Token"])
    assert auth.client.get("/auth/tokens/validate", headers=old).status_code == 200


def test_logout_revokes_a_fernet_token(fernet):
    h = login(fernet, "u1")
    assert fernet.client.delete("/auth/tokens/current", headers=h).status_code == 204
    assert fernet.client.get("/auth/tokens/validate", headers=h).status_code == 401


def test_trust_token_is_fernet_and_dies_with_the_trust(fernet):
    t = make_trust(fernet).json()
    tok = redeem(fernet, t["id"]).json()["token"]
    assert fernet_tokens.is_fernet(tok)
    fernet.client.delete(f"/v3/OS-TRUST/trusts/{t['id']}", headers=login(fernet, "u1"))
    assert fernet.client.get("/auth/tokens/validate", headers={"X-Auth-Token": tok}).status_code == 401


def test_a_forged_fernet_token_is_401(fernet):
    assert fernet.client.get("/auth/tokens/validate", headers={"X-Auth-Token": "gAAAAAforged"}).status_code == 401


def test_other_services_accept_the_fernet_token(fernet, monkeypatch):
    from fastapi import FastAPI
    from shared.auth_middleware import CurrentUser

    app = FastAPI()

    @app.get("/who")
    def who(current: CurrentUser):
        return {"sub": current["sub"], "project": current["project_id"]}

    monkeypatch.setenv("REVOCATION_CHECK", "false")
    c = TestClient(app, raise_server_exceptions=False)
    tok = login(fernet, "u1")["X-Auth-Token"]
    assert c.get("/who", headers={"X-Auth-Token": tok}).json() == {"sub": "u1", "project": "p1"}
    assert c.get("/who", headers={"X-Auth-Token": "gAAAAAforged"}).status_code == 401
    assert auth_middleware  # the module under test


def test_without_keys_fernet_login_fails_closed(auth, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setenv("AUTH_FERNET_KEY_REPOSITORY", str(tmp_path / "none"))
    monkeypatch.setenv("AUTH_TOKEN_FORMAT", "fernet")
    r = auth.client.post("/auth/tokens", json={"username": "u1", "password": "pw"})
    assert r.status_code == 503
