"""Read ACLs on secrets and containers (docs/superpowers/specs/2026-12-22-m4-barbican-design.md, section 4)."""
import pytest

from tests.key_manager.conftest import INTERNAL, bearer

CREATOR = bearer(project="p1", user="u1")
COLLEAGUE = bearer(project="p1", user="u3")
OUTSIDER = bearer(project="p2", user="u2")
ADMIN = bearer(role="admin", project="p1", user="root")
DOMAIN_ADMIN = bearer(project="p1", user="da", domain_admin=True, domain_id="d1")


def make_secret(km, headers=CREATOR, name="s"):
    return km.client.post("/secrets", json={"name": name, "payload": "x"}, headers=headers).json()["id"]


def make_container(km, secret_id, headers=CREATOR):
    return km.client.post("/containers", json={"name": "c", "secret_refs": [secret_id]}, headers=headers).json()["id"]


def acl(km, kind, entity_id, body, headers=CREATOR, method="put"):
    return getattr(km.client, method)(f"/{kind}/{entity_id}/acl", json=body, headers=headers)


def reads(km, secret_id, headers):
    return [km.client.get(f"/secrets/{secret_id}{suffix}", headers=headers).status_code for suffix in ("", "/payload", "/metadata")]


def test_without_an_acl_the_whole_project_reads_and_the_acl_says_so(km):
    sid = make_secret(km)

    assert reads(km, sid, COLLEAGUE) == [200, 200, 200]
    assert km.client.get(f"/secrets/{sid}/acl", headers=CREATOR).json() == {"read": {"users": [], "project-access": True}}


def test_project_access_off_keeps_the_secret_to_its_creator_users_and_admins(km):
    sid = make_secret(km)
    shared = acl(km, "secrets", sid, {"read": {"users": ["u3"], "project-access": False}})
    assert shared.status_code == 200 and shared.json() == {"read": {"users": ["u3"], "project-access": False}}

    assert reads(km, sid, COLLEAGUE) == [200, 200, 200]                       # named in users
    other = bearer(project="p1", user="u4")
    assert reads(km, sid, other) == [404, 404, 404]                           # a project member who is not named: as if absent
    assert reads(km, sid, CREATOR) == [200, 200, 200] and reads(km, sid, ADMIN) == [200, 200, 200]
    assert sid in [s["id"] for s in km.client.get("/secrets", headers=CREATOR).json()]
    assert sid not in [s["id"] for s in km.client.get("/secrets", headers=other).json()]


def test_a_user_of_another_project_can_read_but_not_change(km):
    sid = make_secret(km)
    acl(km, "secrets", sid, {"read": {"users": ["u2"]}})

    assert reads(km, sid, OUTSIDER) == [200, 200, 200]
    assert km.client.put(f"/secrets/{sid}/metadata/k", json={"value": "v"}, headers=OUTSIDER).status_code == 404
    assert km.client.delete(f"/secrets/{sid}", headers=OUTSIDER).status_code == 404
    assert km.client.get(f"/secrets/{sid}/acl", headers=OUTSIDER).status_code == 404
    assert sid not in [s["id"] for s in km.client.get("/secrets", headers=OUTSIDER).json()]   # shared secrets are read by id


def test_someone_who_cannot_read_cannot_change_either(km):
    sid = make_secret(km)
    acl(km, "secrets", sid, {"read": {"project-access": False}})
    other = bearer(project="p1", user="u4")

    assert km.client.delete(f"/secrets/{sid}", headers=other).status_code == 404
    assert km.client.put(f"/secrets/{sid}/metadata/k", json={"value": "v"}, headers=other).status_code == 404
    assert km.client.get(f"/secrets/{sid}", headers=CREATOR).status_code == 200


def test_only_the_creator_and_admins_set_the_acl(km, monkeypatch):
    monkeypatch.setattr("shared.domain.domain_projects", lambda domain_id: ["p1"])   # the domain of d1 is p1
    sid = make_secret(km)
    body = {"read": {"users": ["u3"]}}

    assert acl(km, "secrets", sid, body, headers=COLLEAGUE).status_code == 403
    assert km.client.get(f"/secrets/{sid}/acl", headers=COLLEAGUE).status_code == 403
    assert km.client.delete(f"/secrets/{sid}/acl", headers=COLLEAGUE).status_code == 403
    assert acl(km, "secrets", sid, body, headers=OUTSIDER).status_code == 404
    assert acl(km, "secrets", sid, body, headers=ADMIN).status_code == 200
    assert acl(km, "secrets", sid, body, headers=DOMAIN_ADMIN).status_code == 200
    assert acl(km, "secrets", sid, body, headers=CREATOR).status_code == 200
    other_domain = bearer(project="p9", user="da2", domain_admin=True, domain_id="d9")
    monkeypatch.setattr("shared.domain.domain_projects", lambda domain_id: ["p9"] if domain_id == "d9" else ["p1"])
    assert acl(km, "secrets", sid, body, headers=other_domain).status_code == 404   # a domain admin of another domain


def test_put_replaces_post_changes_what_it_names_and_delete_goes_back_to_the_project(km):
    sid = make_secret(km)
    acl(km, "secrets", sid, {"read": {"users": ["u3", "u4"], "project-access": False}})

    assert acl(km, "secrets", sid, {"read": {"users": ["u5"]}}).json() == {"read": {"users": ["u5"], "project-access": True}}   # replaced
    assert acl(km, "secrets", sid, {"read": {"project-access": False}}, method="post").json() == {"read": {"users": ["u5"], "project-access": False}}
    assert acl(km, "secrets", sid, {"read": {"users": []}}, method="post").json() == {"read": {"users": [], "project-access": False}}

    assert km.client.delete(f"/secrets/{sid}/acl", headers=CREATOR).status_code == 204
    assert km.client.get(f"/secrets/{sid}/acl", headers=CREATOR).json() == {"read": {"users": [], "project-access": True}}
    assert reads(km, sid, COLLEAGUE) == [200, 200, 200]


@pytest.mark.parametrize("body", [
    {}, {"read": {"users": "u3"}}, {"read": {"users": [""]}}, {"read": {"users": [1]}}, {"read": {"users": ["x" * 65]}},
    {"read": {"project-access": "maybe"}}, {"write": {"users": ["u3"]}}, {"read": {"users": [f"u{i}" for i in range(101)]}},
])
def test_a_bad_acl_is_refused(km, body):
    sid = make_secret(km)

    assert acl(km, "secrets", sid, body).status_code == 422
    assert km.client.get(f"/secrets/{sid}/acl", headers=CREATOR).json()["read"]["users"] == []


def test_users_are_listed_once(km):
    sid = make_secret(km)

    assert acl(km, "secrets", sid, {"read": {"users": ["u3", "u3", " u4 "]}}).json()["read"]["users"] == ["u3", "u4"]


def test_services_read_through_the_internal_route_whatever_the_acl(km):
    sid = make_secret(km)
    acl(km, "secrets", sid, {"read": {"users": [], "project-access": False}})

    assert km.client.get(f"/internal/secrets/{sid}", headers=INTERNAL).status_code == 200


def test_a_container_acl_hides_the_container_not_its_secrets(km):
    sid = make_secret(km)
    cid = make_container(km, sid)
    acl(km, "containers", cid, {"read": {"users": ["u2"], "project-access": False}})

    assert km.client.get(f"/containers/{cid}", headers=COLLEAGUE).status_code == 404
    assert km.client.get(f"/containers/{cid}", headers=OUTSIDER).status_code == 200
    assert km.client.get(f"/containers/{cid}", headers=CREATOR).status_code == 200
    assert cid not in [c["id"] for c in km.client.get("/containers", headers=COLLEAGUE).json()]
    assert cid in [c["id"] for c in km.client.get("/containers", headers=CREATOR).json()]
    assert km.client.get(f"/secrets/{sid}", headers=OUTSIDER).status_code == 404   # the secrets have their own ACLs
    assert acl(km, "containers", cid, {"read": {}}, headers=COLLEAGUE).status_code == 404
    assert km.client.delete(f"/containers/{cid}/acl", headers=CREATOR).status_code == 204


def test_a_container_may_hold_a_secret_that_was_shared_with_its_creator(km):
    theirs = make_secret(km, headers=OUTSIDER)
    private = make_secret(km)
    acl(km, "secrets", private, {"read": {"project-access": False}})

    assert km.client.post("/containers", json={"name": "c", "secret_refs": [theirs]}, headers=CREATOR).status_code == 400
    acl(km, "secrets", theirs, {"read": {"users": ["u1"]}}, headers=OUTSIDER)
    assert km.client.post("/containers", json={"name": "c", "secret_refs": [theirs]}, headers=CREATOR).status_code == 201
    assert km.client.post("/containers", json={"name": "c", "secret_refs": [private]}, headers=COLLEAGUE).status_code == 400


def test_deleting_the_secret_or_the_container_drops_its_acl(km):
    sid = make_secret(km)
    cid = make_container(km, sid)
    acl(km, "secrets", sid, {"read": {"users": ["u3"]}})
    acl(km, "containers", cid, {"read": {"users": ["u3"]}})
    internal = make_secret(km)
    acl(km, "secrets", internal, {"read": {"users": ["u3"]}})

    assert km.client.delete(f"/containers/{cid}", headers=CREATOR).status_code == 204
    assert km.client.delete(f"/secrets/{sid}", headers=CREATOR).status_code == 204
    assert km.client.delete(f"/internal/secrets/{internal}", headers=INTERNAL).status_code == 204
    with km.db.SessionLocal() as db:
        assert db.query(km.models.Acl).count() == 0
