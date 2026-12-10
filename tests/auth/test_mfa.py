"""TOTP second factor: enrolment, login with a code, recovery codes, lockout, switching off. The secret lives in key-manager."""
import base64
import time
from datetime import datetime, timedelta

import pytest
import requests
from fastapi.testclient import TestClient

from tests.stack import fresh_service


class FakeKeyManager:
    """The /internal/secrets routes of key-manager, behind requests."""

    def __init__(self):
        self.store: dict[str, str] = {}
        self.down = False
        self.n = 0

    def _check(self):
        if self.down:
            raise requests.ConnectionError("key-manager is down")

    class Resp:
        def __init__(self, status, body=None):
            self.status_code, self._body = status, body or {}

        def json(self):
            return self._body

    def post(self, url, json=None, **kw):
        self._check()
        self.n += 1
        key_id = f"sec-{self.n}"
        given = (json or {}).get("payload")   # a value auth gives (an IdP client secret), else a random passphrase
        self.store[key_id] = given if given is not None else base64.b64encode(bytes([self.n]) * 32).decode()
        return self.Resp(201, {"id": key_id})

    def get(self, url, **kw):
        self._check()
        key_id = url.rsplit("/", 1)[1]
        return self.Resp(200, {"id": key_id, "payload": self.store[key_id]}) if key_id in self.store else self.Resp(404)

    def delete(self, url, **kw):
        self._check()
        self.store.pop(url.rsplit("/", 1)[1], None)
        return self.Resp(204)


@pytest.fixture
def auth(monkeypatch, tmp_path):
    monkeypatch.setenv("KEY_MANAGER_API_URL", "http://km:8014")
    a = fresh_service("auth", monkeypatch, tmp_path)
    km = FakeKeyManager()
    from services.auth.app import mfa_keys

    monkeypatch.setattr(mfa_keys.requests, "post", km.post)
    monkeypatch.setattr(mfa_keys.requests, "get", km.get)
    monkeypatch.setattr(mfa_keys.requests, "delete", km.delete)
    a.km = km
    pw = a.tokens._hash_password("pw")
    with a.db.SessionLocal() as db:
        m = a.models
        db.add_all([m.Domain(id="default", name="Default"), m.Domain(id="d2", name="two")])
        db.flush()
        db.add_all([m.Project(id="p1", name="p-one", domain_id="default"), m.Project(id="pd2", name="p-d2", domain_id="d2")])
        db.flush()
        db.add_all([
            m.User(id="adm", username="adm", email="a@x", password_hash=pw, project_id="p1", domain_id="default", role="admin"),
            m.User(id="u1", username="u1", email="u1@x", password_hash=pw, project_id="p1", domain_id="default"),
            m.User(id="u2", username="u2", email="u2@x", password_hash=pw, project_id="p1", domain_id="default"),
            m.User(id="x1", username="x1", email="x1@x", password_hash=pw, project_id="pd2", domain_id="d2", is_domain_admin=True),
        ])
        db.commit()
    a.client = TestClient(a.app)
    return a


def login(a, user="u1", **extra):
    return a.client.post("/auth/tokens", json={"username": user, "password": "pw", **extra})


def headers(a, user="u1"):
    return {"X-Auth-Token": login(a, user).json()["token"]}


def key_of(a, user_id="u1") -> bytes:
    with a.db.SessionLocal() as db:
        secret_id = db.get(a.models.User, user_id).mfa_secret_id
    return base64.b64decode(a.km.store[secret_id])[:20]


def now_code(a, user_id="u1", offset=0) -> str:
    from services.auth.app import totp

    return totp.code(key_of(a, user_id), int(time.time() // 30) + offset)


def wrong_code(a, user_id="u1") -> str:
    from services.auth.app import totp

    valid = {totp.code(key_of(a, user_id), int(time.time() // 30) + d) for d in range(-3, 4)}
    return next(c for c in (f"{i:06d}" for i in range(1000)) if c not in valid)


def enable(a, user="u1"):
    h = headers(a, user)
    a.client.post("/auth/mfa/totp", headers=h)
    r = a.client.post("/auth/mfa/totp/confirm", json={"code": now_code(a, user)}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()["recovery_codes"]


def user_row(a, user_id="u1"):
    with a.db.SessionLocal() as db:
        u = db.get(a.models.User, user_id)
        db.expunge(u)
        return u


def test_enrolment_returns_the_secret_and_uri_and_keeps_the_secret_in_key_manager(auth):
    r = auth.client.post("/auth/mfa/totp", headers=headers(auth))

    assert r.status_code == 201, r.text
    body = r.json()
    assert body["uri"].startswith("otpauth://totp/CloudX:u1?secret=" + body["secret"])
    assert len(auth.km.store) == 1
    assert base64.b32decode(body["secret"] + "=" * (-len(body["secret"]) % 8)) == key_of(auth)
    row = user_row(auth)
    assert row.mfa_secret_id == "sec-1" and not row.mfa_enabled


def test_the_secret_is_not_in_the_auth_database(auth):
    body = auth.client.post("/auth/mfa/totp", headers=headers(auth)).json()
    row = user_row(auth)

    assert body["secret"] not in "".join(str(v) for v in vars(row).values())


def test_login_does_not_ask_for_a_code_until_the_enrolment_is_confirmed(auth):
    auth.client.post("/auth/mfa/totp", headers=headers(auth))

    assert login(auth).status_code == 201


def test_confirming_with_a_right_code_turns_mfa_on_and_returns_ten_recovery_codes_once(auth):
    h = headers(auth)
    auth.client.post("/auth/mfa/totp", headers=h)

    r = auth.client.post("/auth/mfa/totp/confirm", json={"code": now_code(auth)}, headers=h)

    assert r.status_code == 200 and len(r.json()["recovery_codes"]) == 10
    row = user_row(auth)
    assert row.mfa_enabled and row.mfa_last_step is not None
    assert not any(code in row.mfa_recovery for code in r.json()["recovery_codes"])   # only hashes are stored
    assert auth.client.get("/auth/mfa", headers=headers(auth, "u2")).json() == {"enabled": False, "recovery_codes_left": 0, "webauthn_credentials": 0}


def test_confirming_with_a_wrong_code_leaves_mfa_off(auth):
    h = headers(auth)
    auth.client.post("/auth/mfa/totp", headers=h)

    r = auth.client.post("/auth/mfa/totp/confirm", json={"code": wrong_code(auth)}, headers=h)

    assert r.status_code == 401 and not user_row(auth).mfa_enabled


def test_confirm_without_an_enrolment_and_enrol_when_already_on_are_conflicts(auth):
    h = headers(auth)   # a token from before MFA was on
    assert auth.client.post("/auth/mfa/totp/confirm", json={"code": "123456"}, headers=h).status_code == 409
    enable(auth)

    assert auth.client.post("/auth/mfa/totp", headers=h).status_code == 409


def test_login_without_a_code_is_refused_with_mfa_required_and_no_token(auth):
    enable(auth)

    r = login(auth)

    assert r.status_code == 401 and r.json()["detail"] == "mfa_required"
    assert r.headers["X-Cloudx-MFA"] == "required" and "token" not in r.text


def test_login_with_a_right_code_works_and_the_same_code_cannot_be_used_twice(auth):
    enable(auth)
    row = user_row(auth)
    code = now_code(auth, offset=1)   # a step after the one the confirmation used

    assert login(auth, totp=code).status_code == 201
    assert user_row(auth).mfa_last_step > row.mfa_last_step
    again = login(auth, totp=code)
    assert again.status_code == 401 and again.json()["detail"] == "invalid mfa code"


def test_a_wrong_code_is_refused(auth):
    enable(auth)

    r = login(auth, totp=wrong_code(auth))

    assert r.status_code == 401 and r.json()["detail"] == "invalid mfa code"


def test_a_recovery_code_logs_in_once(auth):
    codes = enable(auth)

    assert login(auth, totp=codes[0]).status_code == 201
    assert login(auth, totp=codes[0]).status_code == 401
    assert login(auth, totp=codes[1]).status_code == 201
    with auth.db.SessionLocal() as db:
        import json

        assert len(json.loads(db.get(auth.models.User, "u1").mfa_recovery)) == 8


def test_five_wrong_codes_lock_mfa_login_for_a_while_even_for_a_right_code(auth):
    enable(auth)
    for _ in range(5):
        assert login(auth, totp=wrong_code(auth)).status_code == 401

    r = login(auth, totp=now_code(auth, offset=1))
    assert r.status_code == 429

    with auth.db.SessionLocal() as db:
        db.get(auth.models.User, "u1").mfa_locked_until = datetime.utcnow() - timedelta(seconds=1)
        db.commit()
    assert login(auth, totp=now_code(auth, offset=1)).status_code == 201
    assert user_row(auth).mfa_failures == 0


def test_a_right_code_resets_the_failure_count(auth):
    enable(auth)
    for _ in range(4):
        login(auth, totp=wrong_code(auth))

    assert login(auth, totp=now_code(auth, offset=1)).status_code == 201
    assert user_row(auth).mfa_failures == 0


def test_the_user_can_switch_mfa_off_with_a_code_and_the_secret_is_deleted_from_key_manager(auth):
    codes = enable(auth)
    token = login(auth, totp=codes[0]).json()["token"]   # a recovery code, so no TOTP step is used up by the login

    r = auth.client.post("/auth/mfa/totp/disable", json={"code": now_code(auth, offset=1)}, headers={"X-Auth-Token": token})

    assert r.status_code == 204, r.text
    assert auth.km.store == {}
    row = user_row(auth)
    assert not row.mfa_enabled and row.mfa_secret_id is None and row.mfa_recovery is None
    assert login(auth).status_code == 201


def test_switching_off_needs_a_valid_code(auth):
    codes = enable(auth)
    token = login(auth, totp=codes[0]).json()["token"]

    r = auth.client.post("/auth/mfa/totp/disable", json={"code": wrong_code(auth)}, headers={"X-Auth-Token": token})

    assert r.status_code == 401 and user_row(auth).mfa_enabled


def test_an_admin_can_reset_a_users_mfa_without_a_code(auth):
    enable(auth)

    r = auth.client.delete("/users/u1/mfa", headers=headers(auth, "adm"))

    assert r.status_code == 204 and auth.km.store == {}
    assert login(auth).status_code == 201


def test_a_plain_user_cannot_reset_someone_elses_mfa(auth):
    enable(auth)

    assert auth.client.delete("/users/u1/mfa", headers=headers(auth, "u2")).status_code == 403
    assert user_row(auth).mfa_enabled


def test_a_domain_admin_cannot_reset_a_user_of_another_domain(auth):
    enable(auth)

    r = auth.client.delete("/users/u1/mfa", headers=headers(auth, "x1"))

    assert r.status_code in (403, 404) and user_row(auth).mfa_enabled


def test_key_manager_down_fails_enrolment_without_changing_the_user(auth):
    h = headers(auth)
    auth.km.down = True

    r = auth.client.post("/auth/mfa/totp", headers=h)

    assert r.status_code == 502 and user_row(auth).mfa_secret_id is None


def test_key_manager_down_at_login_gives_no_token_not_even_a_password_only_one(auth):
    enable(auth)
    auth.km.down = True

    r = login(auth, totp="123456")

    assert r.status_code == 502 and "token" not in r.text


def test_the_user_dict_says_whether_mfa_is_on(auth):
    enable(auth)

    assert auth.client.get("/users/u1", headers=headers(auth, "adm")).json()["mfa_enabled"] is True
    assert auth.client.get("/users/u2", headers=headers(auth, "adm")).json()["mfa_enabled"] is False
