"""SSO with SAML: a provider registered by its metadata URL, the browser login (AuthnRequest by redirect, the signed
answer POSTed to the dashboard's ACS and checked by auth-api, then the dashboard callback with a one-time code),
and what an answer must be to be accepted."""
import shutil
from datetime import timedelta

import pytest

from tests.auth.test_mfa import auth as _auth, headers  # noqa: F401

pytest.importorskip("saml2")
if not shutil.which("xmlsec1"):
    pytest.skip("SAML needs the xmlsec1 tool", allow_module_level=True)

from tests.auth.fake_saml_idp import ENTITY, METADATA_URL, SSO_URL, FakeSamlIdP  # noqa: E402

ACS = "https://cloud.example/api/auth/session/sso/saml/acs"
CALLBACK = "https://cloud.example/api/auth/session/sso/callback"
SP = "https://cloud.example/saml"


@pytest.fixture
def auth(_auth, monkeypatch):  # noqa: F811
    from services.auth.app import saml

    idp = FakeSamlIdP()
    monkeypatch.setattr(saml, "_http_get", idp.get)
    saml.reset()
    _auth.idp = idp
    return _auth


def make_idp(a, name="ks", **extra):
    body = {"name": name, "protocol": "saml", "domain": "default", "issuer": ENTITY, "metadata_url": METADATA_URL,
            "client_id": SP, "redirect_uris": [ACS], **extra}
    return a.client.post("/identity-providers", json=body, headers=headers(a, "adm"))


@pytest.fixture
def ready(auth):
    assert make_idp(auth).status_code == 201
    r = auth.client.post("/identity-providers/ks/mappings", json={"group": "team-a", "project": "p1", "role": "member"},
                         headers=headers(auth, "adm"))
    assert r.status_code == 201
    return auth


def sp_metadata(a, idp="ks"):
    r = a.client.get(f"/auth/sso/{idp}/saml/metadata")
    assert r.status_code == 200, r.text
    return r.text


def start(a, project=None, acs=ACS, idp="ks"):
    body = {"redirect_uri": CALLBACK, "acs_url": acs, **({"project": project} if project else {})}
    r = a.client.post(f"/auth/sso/{idp}/authorize", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def acs(a, url, state, **answer):
    response = a.idp.answer(url, sp_metadata(a), SP, **answer)
    return a.client.post("/auth/sso/saml/acs", json={"saml_response": response, "relay_state": state, "acs_url": ACS})


def login(a, **answer):
    started = start(a)
    r = acs(a, started["authorization_url"], started["state"], **answer)
    assert r.status_code == 200, r.text
    return a.client.post("/auth/sso/callback", json={**r.json(), "redirect_uri": CALLBACK})


# ── the provider ──

def test_a_saml_provider_has_a_metadata_url_and_no_client_secret(auth):
    r = make_idp(auth)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["protocol"] == "saml" and body["metadata_url"] == METADATA_URL and body["client_id"] == SP
    assert auth.km.store == {}
    assert make_idp(auth, name="ks2", client_secret="x").status_code == 422
    assert make_idp(auth, name="ks3", metadata_url=None).status_code == 422
    listed = auth.client.get("/auth/sso/providers").json()["items"]
    assert [(i["name"], i["protocol"]) for i in listed] == [("ks", "saml")]


def test_an_oidc_provider_still_needs_its_client_secret(auth):
    body = {"name": "kc", "domain": "default", "issuer": "https://idp.test", "client_id": "c", "redirect_uris": [CALLBACK]}
    assert auth.client.post("/identity-providers", json=body, headers=headers(auth, "adm")).status_code == 422


def test_a_saml_provider_changes_its_metadata_url_but_takes_no_secret(ready):
    r = ready.client.patch("/identity-providers/ks", json={"metadata_url": METADATA_URL + "?v=2"}, headers=headers(ready, "adm"))
    assert r.status_code == 200 and r.json()["metadata_url"] == METADATA_URL + "?v=2"
    for bad in ({"client_secret": "x"}, {"scopes": "openid"}, {"metadata_url": None}):
        assert ready.client.patch("/identity-providers/ks", json=bad, headers=headers(ready, "adm")).status_code == 422, bad


def test_deleting_a_saml_provider_disables_its_users(ready):
    assert login(ready).status_code == 201
    assert ready.client.delete("/identity-providers/ks", headers=headers(ready, "adm")).status_code == 204
    with ready.db.SessionLocal() as db:
        user = db.query(ready.models.User).filter_by(username="alice").one()
        assert user.enabled is False and user.idp_id is None


def test_the_sp_metadata_names_the_entity_and_the_acs(ready):
    xml = sp_metadata(ready)
    assert f'entityID="{SP}"' in xml and ACS in xml and "AssertionConsumerService" in xml
    assert ready.client.get("/auth/sso/nope/saml/metadata").status_code == 404


# ── the browser login ──

def test_authorize_redirects_to_the_provider_with_an_authn_request(ready):
    started = start(ready)
    assert started["authorization_url"].startswith(SSO_URL + "?SAMLRequest=")
    request_id, acs_url, relay = ready.idp.request_of(started["authorization_url"], sp_metadata(ready))
    assert acs_url == ACS and relay == started["state"]
    with ready.db.SessionLocal() as db:
        req = db.get(ready.models.SsoRequest, started["state"])
        assert req.kind == "saml" and req.nonce == request_id and req.redirect_uri == ACS


def test_an_unregistered_acs_is_refused(ready):
    r = ready.client.post("/auth/sso/ks/authorize", json={"redirect_uri": CALLBACK, "acs_url": "https://evil.example/acs"})
    assert r.status_code == 400
    assert ready.client.post("/auth/sso/ks/authorize", json={"redirect_uri": CALLBACK}).status_code == 400


def test_a_signed_answer_logs_the_user_in_with_the_mapped_role(ready):
    r = login(ready)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["user"]["username"] == "alice" and body["project"]["id"] == "p1"
    with ready.db.SessionLocal() as db:
        user = db.query(ready.models.User).filter_by(username="alice").one()
        assert user.idp_subject == "sub-alice" and user.email == "alice@idp.test" and user.role == "member"


def test_a_signed_assertion_in_an_unsigned_response_is_enough(ready):
    assert login(ready, sign_response=False, sign_assertion=True).status_code == 201


def test_the_same_subject_is_the_same_user_on_the_next_login(ready):
    first = login(ready).json()["user"]["id"]
    assert login(ready, attributes={"preferred_username": ["alice2"], "groups": ["team-a"]}).json()["user"]["id"] == first


@pytest.mark.parametrize("answer", [
    {"sign_response": False, "sign_assertion": False},
    {"in_response_to": "id-of-another-request"},
])
def test_unsigned_or_unsolicited_answers_are_refused(ready, answer):
    started = start(ready)
    r = acs(ready, started["authorization_url"], started["state"], **answer)
    assert r.status_code == 401, r.text


def test_an_answer_signed_with_another_key_is_refused(ready):
    started = start(ready)
    r = acs(ready, started["authorization_url"], started["state"], signer=FakeSamlIdP())
    assert r.status_code == 401, r.text


def test_a_changed_answer_is_refused(ready):
    import base64

    started = start(ready)
    response = ready.idp.answer(started["authorization_url"], sp_metadata(ready), SP)
    xml = base64.b64decode(response).decode().replace("team-a", "team-b")
    r = ready.client.post("/auth/sso/saml/acs", json={"saml_response": base64.b64encode(xml.encode()).decode(),
                                                      "relay_state": started["state"], "acs_url": ACS})
    assert r.status_code == 401, r.text


def test_an_answer_for_one_login_does_not_finish_another(ready):
    first, second = start(ready), start(ready)
    response = ready.idp.answer(first["authorization_url"], sp_metadata(ready), SP)
    r = ready.client.post("/auth/sso/saml/acs", json={"saml_response": response, "relay_state": second["state"], "acs_url": ACS})
    assert r.status_code == 401


def test_an_answer_meant_for_another_service_provider_is_refused(ready):
    started = start(ready)
    elsewhere = "https://other.example/sp"
    other = ready.idp.answer(started["authorization_url"], sp_metadata(ready).replace(SP, elsewhere), elsewhere)
    r = ready.client.post("/auth/sso/saml/acs", json={"saml_response": other, "relay_state": started["state"], "acs_url": ACS})
    assert r.status_code == 401


def test_a_transient_name_id_is_refused(ready):
    started = start(ready)
    r = acs(ready, started["authorization_url"], started["state"], name_format="transient")
    assert r.status_code == 401 and "persistent" in r.json()["detail"]


def test_the_acs_answers_once_and_the_code_works_once(ready):
    started = start(ready)
    response = ready.idp.answer(started["authorization_url"], sp_metadata(ready), SP)
    body = {"saml_response": response, "relay_state": started["state"], "acs_url": ACS}
    first = ready.client.post("/auth/sso/saml/acs", json=body)
    assert first.status_code == 200
    assert ready.client.post("/auth/sso/saml/acs", json=body).status_code == 400
    assert ready.client.post("/auth/sso/callback", json={**first.json(), "redirect_uri": CALLBACK}).status_code == 201
    assert ready.client.post("/auth/sso/callback", json={**first.json(), "redirect_uri": CALLBACK}).status_code == 400


def test_a_wrong_code_ends_the_login(ready):
    started = start(ready)
    good = acs(ready, started["authorization_url"], started["state"]).json()
    r = ready.client.post("/auth/sso/callback", json={"state": good["state"], "code": "guess", "redirect_uri": CALLBACK})
    assert r.status_code == 400
    assert ready.client.post("/auth/sso/callback", json={**good, "redirect_uri": CALLBACK}).status_code == 400


def test_the_callback_before_the_provider_answered_is_refused(ready):
    started = start(ready)
    r = ready.client.post("/auth/sso/callback", json={"state": started["state"], "code": "x", "redirect_uri": CALLBACK})
    assert r.status_code == 400


def test_the_acs_must_be_the_one_the_login_started_with(ready):
    started = start(ready)
    response = ready.idp.answer(started["authorization_url"], sp_metadata(ready), SP)
    r = ready.client.post("/auth/sso/saml/acs", json={"saml_response": response, "relay_state": started["state"],
                                                      "acs_url": "https://other.example/acs"})
    assert r.status_code == 400


def test_an_expired_login_is_refused(ready):
    started = start(ready)
    with ready.db.SessionLocal() as db:
        req = db.get(ready.models.SsoRequest, started["state"])
        req.expires_at = req.expires_at - timedelta(hours=1)
        db.commit()
    assert acs(ready, started["authorization_url"], started["state"]).status_code == 400


def test_no_matching_group_is_refused_and_no_user_is_made(ready):
    r = login(ready, attributes={"preferred_username": ["bob"], "groups": ["other"]})
    assert r.status_code == 403
    with ready.db.SessionLocal() as db:
        assert db.query(ready.models.User).filter_by(username="bob").count() == 0


def test_a_saml_provider_has_no_device_login(ready):
    r = ready.client.post("/auth/sso/ks/device", json={})
    assert r.status_code == 400 and "OpenID Connect" in r.json()["detail"]


# ── the provider's metadata and the xmlsec1 tool ──

def test_metadata_that_cannot_be_fetched_or_names_another_entity_is_a_502(ready):
    from services.auth.app import saml

    ready.idp.down = True
    assert ready.client.post("/auth/sso/ks/authorize", json={"redirect_uri": CALLBACK, "acs_url": ACS}).status_code == 502
    ready.idp.down = False
    saml.reset()
    ready.idp.metadata_override = FakeSamlIdP(entity="https://someone.else/idp").metadata()
    assert ready.client.post("/auth/sso/ks/authorize", json={"redirect_uri": CALLBACK, "acs_url": ACS}).status_code == 502


def test_without_xmlsec1_saml_answers_503(ready, monkeypatch):
    monkeypatch.setenv("AUTH_SAML_XMLSEC_BINARY", "/nonexistent/xmlsec1")
    r = ready.client.post("/auth/sso/ks/authorize", json={"redirect_uri": CALLBACK, "acs_url": ACS})
    assert r.status_code == 503 and "xmlsec1" in r.json()["detail"]
