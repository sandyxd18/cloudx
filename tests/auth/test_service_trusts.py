"""Trusts to a service: it goes on with a user's job when the user's own token is gone."""
import pytest

from tests.auth.test_trusts import auth, login, set_role  # noqa: F401

KEY = {"X-Internal-Token": "it"}


@pytest.fixture(autouse=True)
def internal(monkeypatch):
    monkeypatch.setenv("INTERNAL_TOKEN", "it")


def give(auth, who="u1", **headers):  # noqa: F811
    return auth.client.post("/internal/trusts", json={"service": "orchestration"}, headers={**login(auth, who), **KEY, **headers})


def take(auth, tid, service="orchestration", headers=KEY):  # noqa: F811
    return auth.client.post(f"/internal/trusts/{tid}/token", json={"service": service}, headers=headers)


def test_the_token_is_the_users_in_the_same_project(auth):  # noqa: F811
    r = give(auth)
    assert r.status_code == 201, r.text
    got = take(auth, r.json()["id"])
    assert got.status_code == 201, got.text
    claims = auth.tokens._decode_token(got.json()["token"])
    mine = auth.tokens._decode_token(login(auth, "u1")["X-Auth-Token"])
    assert {k: claims[k] for k in ("sub", "project_id", "role", "roles", "scope_type")} == {k: mine[k] for k in ("sub", "project_id", "role", "roles", "scope_type")}
    assert claims["trust_id"] == r.json()["id"]


def test_only_a_service_gives_and_takes(auth):  # noqa: F811
    assert auth.client.post("/internal/trusts", json={"service": "orchestration"}, headers=login(auth, "adm")).status_code == 403
    assert auth.client.post("/internal/trusts", json={"service": "orchestration"}, headers=KEY).status_code == 401
    tid = give(auth).json()["id"]
    assert take(auth, tid, headers=login(auth, "adm")).status_code == 403
    assert take(auth, tid, service="dns").status_code == 401 and take(auth, "nope").status_code == 401
    # nobody redeems it on the public route
    assert auth.client.post("/auth/tokens/trust", json={"trust_id": tid}, headers=login(auth, "u2")).status_code == 403


def test_without_an_internal_token_the_routes_are_closed(auth, monkeypatch):  # noqa: F811
    monkeypatch.delenv("INTERNAL_TOKEN")
    assert give(auth).status_code == 403


def test_the_user_sees_it_and_can_end_it(auth):  # noqa: F811
    tid = give(auth).json()["id"]
    [seen] = auth.client.get("/v3/OS-TRUST/trusts", headers=login(auth, "u1")).json()["trusts"]
    assert (seen["id"], seen["service"], seen["trustee_user_id"]) == (tid, "orchestration", None)
    assert auth.client.get("/v3/OS-TRUST/trusts", headers=login(auth, "u2")).json()["trusts"] == []
    assert auth.client.delete(f"/v3/OS-TRUST/trusts/{tid}", headers=login(auth, "u1")).status_code == 204
    assert take(auth, tid).status_code == 401


def test_what_the_user_lost_the_service_lost(auth):  # noqa: F811
    set_role(auth, "u1", "p1", "admin")
    tid = give(auth).json()["id"]
    set_role(auth, "u1", "p1", None)
    assert take(auth, tid).status_code == 401
    tid = give(auth, "u2").json()["id"]
    with auth.db.SessionLocal() as db:
        db.get(auth.models.User, "u2").enabled = False
        db.commit()
    assert take(auth, tid).status_code == 401


def test_a_token_of_a_trust_gives_no_trust(auth):  # noqa: F811
    token = take(auth, give(auth).json()["id"]).json()["token"]
    assert auth.client.post("/internal/trusts", json={"service": "orchestration"}, headers={"X-Auth-Token": token, **KEY}).status_code == 403


def test_the_service_ends_it_and_the_token_dies(auth):  # noqa: F811
    tid = give(auth).json()["id"]
    token = take(auth, tid).json()["token"]
    check = lambda: auth.client.get("/auth/tokens/validate", headers={"X-Auth-Token": token}).status_code   # noqa: E731
    assert check() == 200
    assert auth.client.request("DELETE", f"/internal/trusts/{tid}", json={"service": "dns"}, headers=KEY).status_code == 204 and check() == 200
    assert auth.client.request("DELETE", f"/internal/trusts/{tid}", json={"service": "orchestration"}, headers=KEY).status_code == 204
    assert check() == 401 and take(auth, tid).status_code == 401


def test_it_ends_after_a_day_and_old_ones_go(auth):  # noqa: F811
    from datetime import timedelta
    old = give(auth).json()["id"]
    with auth.db.SessionLocal() as db:
        t = db.get(auth.models.Trust, old)
        assert timedelta(hours=23) < t.expires_at - auth.models.utcnow() <= timedelta(hours=24)
        t.expires_at = auth.models.utcnow() - timedelta(seconds=1)
        db.commit()
    assert take(auth, old).status_code == 401
    give(auth)
    with auth.db.SessionLocal() as db:
        assert db.get(auth.models.Trust, old) is None
