"""Certificate containers for other services: kept for a user, used on behalf of one, read, and let go."""
import json

import pytest

from tests.key_manager.conftest import INTERNAL, bearer
from tests.pem import pair

USER, COLLEAGUE, OUTSIDER, ADMIN = bearer(), bearer(user="u3"), bearer(project="p2", user="u2"), bearer(role="admin", user="root")
USE = {"service": "load-balancer", "resource_type": "certificate", "resource_id": "c1"}
ONE = pair()


def as_(user="u1", project="p1", role="member"):
    return {**INTERNAL, "X-Caller-Claims": json.dumps({"sub": user, "project_id": project, "role": role, "roles": [role]})}


def keep(km, use=USE, headers=INTERNAL, **extra):
    r = km.client.post("/internal/containers", headers=headers, json={
        "project_id": "p1", "creator_id": "u1", "name": "www", "certificate": ONE["certificate_pem"], "private_key": ONE["private_key_pem"], "consumer": use, **extra})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def refs(km, cid, headers=ADMIN):
    return {r["name"]: r["secret_id"] for r in km.client.get(f"/containers/{cid}", headers=headers).json()["secret_refs"]}


def own(km, headers=USER, **secrets):
    ids = [{"name": n, "secret_id": km.client.post("/secrets", headers=headers, json={"name": n, "secret_type": "opaque", **(s if isinstance(s, dict) else {"payload": s})}).json()["id"]}
           for n, s in secrets.items()]
    return km.client.post("/containers", headers=headers, json={"name": "mine", "container_type": "certificate", "secret_refs": ids}).json()["id"]


def use(km, cid, headers=None, body=USE):
    return km.client.post(f"/internal/containers/{cid}/use", headers=headers or as_(), json=body)


def release(km, cid, dispose=False, body=USE):
    r = km.client.delete(f"/internal/containers/{cid}/consumers", headers=INTERNAL, params={**body, "dispose": dispose})
    assert r.status_code == 204, r.text


def test_a_kept_certificate_is_the_projects_but_its_key_only_the_creators(km):
    cid = keep(km, intermediates="chain")
    got = km.client.get(f"/internal/containers/{cid}", headers=INTERNAL).json()
    assert got["payloads"] == {"certificate": ONE["certificate_pem"], "private_key": ONE["private_key_pem"], "intermediates": "chain"} and got["container_type"] == "certificate"
    parts = refs(km, cid, COLLEAGUE)
    assert set(parts) == {"certificate", "private_key", "intermediates"}
    seen = [[km.client.get(f"/secrets/{parts[p]}/payload", headers=h).status_code for h in (USER, COLLEAGUE, OUTSIDER, ADMIN)] for p in ("certificate", "private_key")]
    assert seen == [[200, 200, 404, 200], [200, 404, 404, 200]]


def test_a_key_that_nobody_gave_is_the_admins_only(km):
    key = refs(km, keep(km, creator_id=None))["private_key"]
    assert [km.client.get(f"/secrets/{key}", headers=h).status_code for h in (USER, ADMIN)] == [404, 200]


@pytest.mark.parametrize("method, path", [("POST", "/internal/containers"), ("GET", "/internal/containers/x"), ("DELETE", "/internal/containers/x/consumers")])
def test_users_do_not_get_in(km, method, path):
    assert km.client.request(method, path, headers=USER).status_code == 403
    assert km.client.request(method, path).status_code == 401


def test_nothing_in_use_can_be_deleted_not_even_a_part(km):
    cid = own(km, certificate="a", private_key="b")
    parts = refs(km, cid, USER)
    r = use(km, cid)
    assert r.status_code == 200 and r.json()["payloads"] == {"certificate": "a", "private_key": "b"} and r.json()["name"] == "mine"
    assert use(km, cid).status_code == 200 and len(km.client.get(f"/containers/{cid}/consumers", headers=USER).json()) == 1
    assert km.client.delete(f"/containers/{cid}", headers=USER).status_code == 409
    refused = km.client.delete(f"/secrets/{parts['private_key']}", headers=USER)
    assert refused.status_code == 409 and cid in refused.json()["detail"]
    release(km, cid)
    release(km, cid)   # gone already is gone
    assert km.client.delete(f"/secrets/{parts['private_key']}", headers=USER).status_code == 204
    assert km.client.delete(f"/containers/{cid}", headers=USER).status_code == 204


def test_an_admin_may_force_it(km):
    cid = own(km, certificate="a", private_key="b")
    use(km, cid)
    key = refs(km, cid)["private_key"]
    assert km.client.delete(f"/secrets/{key}?force=true", headers=USER).status_code == 403
    assert km.client.delete(f"/secrets/{key}?force=true", headers=ADMIN).status_code == 204


def test_one_uses_what_one_may_read(km):
    cid = own(km, certificate="a", private_key="b")
    assert use(km, cid, as_("u2", "p2")).status_code == 404
    assert use(km, "ctr-nope").status_code == 404
    key = refs(km, cid)["private_key"]
    km.client.put(f"/secrets/{key}/acl", headers=USER, json={"read": {"users": [], "project-access": False}})
    assert use(km, cid, as_("u3")).status_code == 404   # the container is the project's, its key is not
    assert km.client.get(f"/containers/{cid}/consumers", headers=USER).json() == []
    assert use(km, cid).status_code == 200


def test_the_policy_of_the_payload_counts(km, monkeypatch):
    cid = own(km, certificate="a", private_key="b")
    policy = km.internal_containers.policy
    real = policy.check
    monkeypatch.setattr(policy, "check", lambda action, user, *a: real("key-manager:secret:force-delete" if action == "key-manager:secret:payload" else action, user, *a))
    assert use(km, cid).status_code == 403


def test_a_part_without_a_payload_or_that_is_no_text(km):
    cid = own(km, certificate="a", private_key={"payload": None})
    assert use(km, cid).status_code == 400
    cid = own(km, certificate="a", private_key={"payload": "/////w==", "payload_content_encoding": "base64"})
    assert use(km, cid).status_code == 400
    cid = own(km, certificate="a", private_key={"payload": "aGk=", "payload_content_encoding": "base64"})
    assert use(km, cid).json()["payloads"]["private_key"] == "hi"


def test_what_was_kept_goes_when_the_last_one_lets_go(km):
    cid, other = keep(km), {**USE, "resource_id": "c2"}
    parts = refs(km, cid)
    assert use(km, cid, body=other).status_code == 200
    release(km, cid, dispose=True)
    assert km.client.get(f"/internal/containers/{cid}", headers=INTERNAL).status_code == 200
    release(km, cid, dispose=True, body=other)
    assert km.client.get(f"/internal/containers/{cid}", headers=INTERNAL).status_code == 404
    assert [km.client.get(f"/secrets/{s}", headers=ADMIN).status_code for s in parts.values()] == [404, 404]
    release(km, cid, dispose=True)


def test_a_secret_that_something_else_uses_stays(km):
    cid = keep(km)
    parts = refs(km, cid)
    km.client.post("/containers", headers=USER, json={"name": "g", "secret_refs": [parts["certificate"]]})
    km.client.post(f"/secrets/{parts['private_key']}/consumers", headers=USER, json={**USE, "resource_id": "z"})
    release(km, cid, dispose=True)
    assert km.client.get(f"/containers/{cid}", headers=ADMIN).status_code == 404
    assert [km.client.get(f"/secrets/{s}", headers=ADMIN).status_code for s in parts.values()] == [200, 200]
