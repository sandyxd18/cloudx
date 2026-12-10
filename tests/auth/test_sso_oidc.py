"""SSO with OpenID Connect: identity providers and their group mappings, the browser login (code + PKCE),
the CLI login (device code), and what an id_token must be to be accepted."""
import urllib.parse
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from tests.auth.fake_idp import ISSUER, FakeIdP
from tests.auth.test_mfa import auth as _auth, headers  # noqa: F401

REDIRECT = "https://cloud.example/api/auth/session/sso/callback"


@pytest.fixture
def auth(_auth, monkeypatch):  # noqa: F811
    from services.auth.app import oidc

    idp = FakeIdP()
    monkeypatch.setattr(oidc, "_http_get", idp.get)
    monkeypatch.setattr(oidc, "_http_post", idp.post)
    oidc.reset()
    with _auth.db.SessionLocal() as db:
        db.add(_auth.models.Project(id="p2", name="p-two", domain_id="default"))
        db.commit()
    _auth.idp = idp
    return _auth


def make_idp(a, name="kc", domain="default", **extra):
    body = {"name": name, "domain": domain, "issuer": ISSUER, "client_id": "cloudx", "client_secret": "kc-secret",
            "redirect_uris": [REDIRECT], **extra}
    return a.client.post("/identity-providers", json=body, headers=headers(a, "adm"))


def add_mapping(a, group="team-a", project="p1", role="member", idp="kc", user="adm"):
    return a.client.post(f"/identity-providers/{idp}/mappings", json={"group": group, "project": project, "role": role},
                         headers=headers(a, user))


@pytest.fixture
def ready(auth):
    assert make_idp(auth).status_code == 201
    assert add_mapping(auth).status_code == 201
    return auth


def browser_login(a, claims=None, project=None, idp="kc", redirect=REDIRECT):
    body = {"redirect_uri": redirect, **({"project": project} if project else {})}
    r = a.client.post(f"/auth/sso/{idp}/authorize", json=body)
    assert r.status_code == 200, r.text
    code, state = a.idp.approve(r.json()["authorization_url"], claims)
    return a.client.post("/auth/sso/callback", json={"state": state, "code": code, "redirect_uri": redirect})


def claims(**kw):
    return {"sub": "sub-alice", "preferred_username": "alice", "email": "alice@idp.test", "groups": ["team-a"], **kw}


# ── identity providers ──

def test_admin_registers_an_idp_and_the_secret_goes_to_key_manager(auth):
    r = make_idp(auth)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["name"] == "kc" and body["domain_id"] == "default" and body["protocol"] == "oidc"
    assert "client_secret" not in body and "client_secret_id" not in body
    assert "kc-secret" in auth.km.store.values()
    assert body["scopes"] == "openid profile email" and body["groups_claim"] == "groups" and body["mfa_trusted"] is False


def test_only_an_admin_registers_or_changes_an_idp(auth):
    for user in ("u1", "x1"):
        r = auth.client.post("/identity-providers", headers=headers(auth, user), json={
            "name": "kc", "domain": "default", "issuer": ISSUER, "client_id": "c", "client_secret": "s", "redirect_uris": [REDIRECT]})
        assert r.status_code == 403, (user, r.text)
    make_idp(auth)
    assert auth.client.patch("/identity-providers/kc", json={"mfa_trusted": True}, headers=headers(auth, "x1")).status_code == 403
    r = auth.client.patch("/identity-providers/kc", json={"mfa_trusted": True}, headers=headers(auth, "adm"))
    assert r.status_code == 200 and r.json()["mfa_trusted"] is True


def test_idp_names_are_unique_and_need_https_redirects_or_localhost(auth):
    assert make_idp(auth).status_code == 201
    assert make_idp(auth).status_code == 409
    assert make_idp(auth, name="x", redirect_uris=["ftp://a/b"]).status_code == 422
    assert make_idp(auth, name="y", redirect_uris=["http://localhost:8443/cb"]).status_code == 201


def test_a_domain_admin_lists_only_the_idps_of_its_domain(auth):
    make_idp(auth)
    make_idp(auth, name="kc2", domain="d2")
    assert {i["name"] for i in auth.client.get("/identity-providers", headers=headers(auth, "adm")).json()["items"]} == {"kc", "kc2"}
    assert [i["name"] for i in auth.client.get("/identity-providers", headers=headers(auth, "x1")).json()["items"]] == ["kc2"]
    assert auth.client.get("/identity-providers", headers=headers(auth, "u1")).status_code == 403


def test_mappings_give_member_or_reader_in_a_project_of_the_idp_domain(auth):
    make_idp(auth, name="kc2", domain="d2")
    assert add_mapping(auth, project="pd2", idp="kc2", user="x1").status_code == 201   # domain admin of d2
    assert add_mapping(auth, project="pd2", idp="kc2", role="admin", user="adm").status_code == 422
    assert add_mapping(auth, project="p1", idp="kc2", user="adm").status_code == 400   # p1 is in another domain
    make_idp(auth)
    assert add_mapping(auth, idp="kc", user="x1").status_code == 404                   # not x1's domain
    listed = auth.client.get("/identity-providers/kc2/mappings", headers=headers(auth, "x1")).json()["items"]
    assert [(m["group"], m["project_id"], m["role"]) for m in listed] == [("team-a", "pd2", "member")]


def test_the_public_list_shows_enabled_providers_without_secrets(ready):
    make_idp(ready, name="off", enabled=False)
    items = ready.client.get("/auth/sso/providers").json()["items"]
    assert [i["name"] for i in items] == ["kc"]
    assert set(items[0]) == {"name", "display_name", "protocol", "domain"}


# ── browser login ──

def test_authorize_builds_a_pkce_request(ready):
    r = ready.client.post("/auth/sso/kc/authorize", json={"redirect_uri": REDIRECT})
    assert r.status_code == 200, r.text
    url = urllib.parse.urlsplit(r.json()["authorization_url"])
    q = dict(urllib.parse.parse_qsl(url.query))
    assert url.geturl().startswith(f"{ISSUER}/protocol/openid-connect/auth?")
    assert q["code_challenge_method"] == "S256" and len(q["code_challenge"]) == 43
    assert q["scope"] == "openid profile email" and q["redirect_uri"] == REDIRECT and q["state"] == r.json()["state"]
    assert len(q["nonce"]) >= 32 and len(q["state"]) >= 32


def test_an_unregistered_redirect_is_refused(ready):
    r = ready.client.post("/auth/sso/kc/authorize", json={"redirect_uri": "https://evil.example/cb"})
    assert r.status_code == 400


def test_first_login_creates_the_user_in_the_idp_domain_with_the_mapped_role(ready):
    r = browser_login(ready)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["project"]["id"] == "p1" and body["user"]["username"] == "alice"
    with ready.db.SessionLocal() as db:
        u = db.get(ready.models.User, body["user"]["id"])
        assert u.domain_id == "default" and u.idp_subject == "sub-alice" and u.role == "member"
    info = ready.client.get("/auth/tokens/validate", headers={"X-Auth-Token": body["token"]}).json()
    assert info["project_id"] == "p1" and info["role"] == "member"


def test_the_next_login_is_the_same_user_and_follows_group_changes(ready):
    add_mapping(ready, group="team-b", project="p2", role="reader")
    first = browser_login(ready).json()["user"]["id"]
    r = browser_login(ready, claims(groups=["team-b"]))
    assert r.status_code == 201 and r.json()["user"]["id"] == first and r.json()["project"]["id"] == "p2"
    with ready.db.SessionLocal() as db:
        roles = {(ra.project_id, ra.role) for ra in db.query(ready.models.RoleAssignment).filter_by(user_id=first)}
    assert roles == {("p2", "reader")}   # team-a's p1 is gone with the group


def test_a_project_can_be_chosen_among_the_mapped_ones(ready):
    add_mapping(ready, group="team-a", project="p2", role="reader")
    r = browser_login(ready, project="p-two")
    assert r.status_code == 201 and r.json()["project"]["id"] == "p2"
    assert browser_login(ready, project="pd2").status_code in (403, 404)


def test_no_matching_group_is_refused_and_creates_no_user(ready):
    r = browser_login(ready, claims(groups=["other"]))
    assert r.status_code == 403
    with ready.db.SessionLocal() as db:
        assert db.query(ready.models.User).filter_by(username="alice").count() == 0


def test_a_star_mapping_takes_everyone(ready):
    add_mapping(ready, group="*", project="p2", role="reader")
    r = browser_login(ready, claims(groups=[]))
    assert r.status_code == 201 and r.json()["project"]["id"] == "p2"


def test_a_state_works_once_and_is_bound_to_its_redirect(ready):
    r = ready.client.post("/auth/sso/kc/authorize", json={"redirect_uri": REDIRECT})
    code, state = ready.idp.approve(r.json()["authorization_url"])
    assert ready.client.post("/auth/sso/callback", json={"state": state, "code": code, "redirect_uri": "https://other/cb"}).status_code == 400
    r = ready.client.post("/auth/sso/kc/authorize", json={"redirect_uri": REDIRECT})
    code, state = ready.idp.approve(r.json()["authorization_url"])
    assert ready.client.post("/auth/sso/callback", json={"state": state, "code": code, "redirect_uri": REDIRECT}).status_code == 201
    assert ready.client.post("/auth/sso/callback", json={"state": state, "code": code, "redirect_uri": REDIRECT}).status_code == 400
    assert ready.client.post("/auth/sso/callback", json={"state": "nope", "code": code, "redirect_uri": REDIRECT}).status_code == 400


def test_an_expired_state_is_refused(ready, monkeypatch):
    from services.auth.app import sso

    r = ready.client.post("/auth/sso/kc/authorize", json={"redirect_uri": REDIRECT})
    code, state = ready.idp.approve(r.json()["authorization_url"])
    later = sso._now() + timedelta(minutes=11)
    monkeypatch.setattr(sso, "_now", lambda: later)
    assert ready.client.post("/auth/sso/callback", json={"state": state, "code": code, "redirect_uri": REDIRECT}).status_code == 400


@pytest.mark.parametrize("bad", [{"nonce": "other"}, {"aud": "someone-else"}, {"iss": "https://evil.example"},
                                 {"exp": 1000}, {"sub": ""}])
def test_a_bad_id_token_is_refused(ready, bad):
    ready.idp.override = bad
    r = browser_login(ready)
    assert r.status_code == 401, (bad, r.text)


def test_a_wrong_signature_is_refused(ready):
    ready.idp.sign_with = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    assert browser_login(ready).status_code == 401


def test_a_discovery_naming_another_issuer_is_refused(ready):
    from services.auth.app import oidc

    oidc.reset()
    ready.idp.discovery_issuer = "https://evil.example"
    r = ready.client.post("/auth/sso/kc/authorize", json={"redirect_uri": REDIRECT})
    assert r.status_code == 502


def test_an_unreachable_idp_is_502(ready):
    from services.auth.app import oidc

    oidc.reset()
    ready.idp.down = True
    assert ready.client.post("/auth/sso/kc/authorize", json={"redirect_uri": REDIRECT}).status_code == 502


def test_a_disabled_idp_cannot_be_used(ready):
    ready.client.patch("/identity-providers/kc", json={"enabled": False}, headers=headers(ready, "adm"))
    assert ready.client.post("/auth/sso/kc/authorize", json={"redirect_uri": REDIRECT}).status_code == 404


def test_an_sso_user_has_no_usable_password(ready):
    browser_login(ready)
    for pw in ("", "!", "x"):
        assert ready.client.post("/auth/tokens", json={"username": "alice", "password": pw}).status_code == 401


def test_a_local_user_with_that_name_is_not_taken_over(ready):
    r = browser_login(ready, claims(preferred_username="u1", email="new@idp.test"))
    assert r.status_code == 409
    with ready.db.SessionLocal() as db:
        assert db.get(ready.models.User, "u1").idp_subject is None


def test_an_email_used_by_someone_else_is_not_copied(ready):
    r = browser_login(ready, claims(email="u1@x"))
    assert r.status_code == 201
    assert r.json()["user"]["email"] != "u1@x"


def test_mfa_required_takes_only_a_trusted_idp(ready):
    adm = headers(ready, "adm")   # taken before p1 requires MFA: adm has no factor and would get an enrolment token after
    ready.client.put("/projects/p1", json={"mfa_required": True}, headers=adm)
    r = browser_login(ready)
    assert r.status_code == 403 and "mfa" in r.text.lower()
    assert ready.client.patch("/identity-providers/kc", json={"mfa_trusted": True}, headers=adm).status_code == 200
    r = browser_login(ready)
    assert r.status_code == 201 and not r.json().get("mfa_enrolment_required")


def test_deleting_the_idp_disables_its_users_and_drops_the_secret(ready):
    uid = browser_login(ready).json()["user"]["id"]
    assert ready.client.delete("/identity-providers/kc", headers=headers(ready, "adm")).status_code == 204
    with ready.db.SessionLocal() as db:
        assert db.get(ready.models.User, uid).enabled is False
        assert db.query(ready.models.IdpMapping).count() == 0
    assert "kc-secret" not in ready.km.store.values()


# ── CLI login (device code) ──

def later(monkeypatch, seconds):
    from services.auth.app import sso

    t = sso._now() + timedelta(seconds=seconds)
    monkeypatch.setattr(sso, "_now", lambda: t)


def test_device_login(ready, monkeypatch):
    r = ready.client.post("/auth/sso/kc/device", json={})
    assert r.status_code == 200, r.text
    start = r.json()
    assert start["user_code"] and start["verification_uri"] and start["interval"] == 5 and "device_code" not in start
    r = ready.client.post("/auth/sso/device/token", json={"request_id": start["request_id"]})
    assert r.status_code == 400 and r.json()["detail"] == "authorization_pending"
    r = ready.client.post("/auth/sso/device/token", json={"request_id": start["request_id"]})
    assert r.status_code == 400 and r.json()["detail"] == "slow_down"   # polled again before the interval, the provider is not asked
    ready.idp.approve_device(start["user_code"])
    later(monkeypatch, seconds=6)
    r = ready.client.post("/auth/sso/device/token", json={"request_id": start["request_id"]})
    assert r.status_code == 201, r.text
    assert r.json()["project"]["id"] == "p1" and r.json()["token"]
    assert ready.client.post("/auth/sso/device/token", json={"request_id": start["request_id"]}).status_code == 400


def test_a_device_request_id_is_not_a_state(ready):
    """A code-flow state cannot be polled as a device request, and the other way round."""
    r = ready.client.post("/auth/sso/kc/authorize", json={"redirect_uri": REDIRECT})
    assert ready.client.post("/auth/sso/device/token", json={"request_id": r.json()["state"]}).status_code == 400
    d = ready.client.post("/auth/sso/kc/device", json={}).json()
    assert ready.client.post("/auth/sso/callback", json={"state": d["request_id"], "code": "x", "redirect_uri": REDIRECT}).status_code == 400


def test_mfa_required_on_the_domain_also_counts(ready):
    adm = headers(ready, "adm")
    assert ready.client.patch("/v3/domains/default", json={"mfa_required": True}, headers=adm).status_code == 200
    assert browser_login(ready).status_code == 403


def test_a_disabled_sso_user_cannot_sign_in(ready):
    uid = browser_login(ready).json()["user"]["id"]
    with ready.db.SessionLocal() as db:
        db.get(ready.models.User, uid).enabled = False
        db.commit()
    assert browser_login(ready).status_code == 403
