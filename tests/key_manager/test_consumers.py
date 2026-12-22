"""Consumers: what uses a secret or a container; deleting one that is in use is refused unless an admin forces it."""
from tests.key_manager.conftest import INTERNAL, bearer

CREATOR = bearer(project="p1", user="u1")
COLLEAGUE = bearer(project="p1", user="u3")
OUTSIDER = bearer(project="p2", user="u2")
ADMIN = bearer(role="admin", project="p1", user="root")
USE = {"service": "block-store", "resource_type": "volume", "resource_id": "vol-1", "resource_url": "http://x/volumes/vol-1"}


def make_secret(km, headers=CREATOR):
    return km.client.post("/secrets", json={"name": "s", "payload": "x"}, headers=headers).json()["id"]


def make_container(km, headers=CREATOR):
    return km.client.post("/containers", json={"name": "c", "secret_refs": [make_secret(km, headers)]}, headers=headers).json()["id"]


def add(km, kind, entity_id, body=USE, headers=CREATOR):
    return km.client.post(f"/{kind}/{entity_id}/consumers", json=body, headers=headers)


def remove(km, kind, entity_id, body=USE, headers=CREATOR):
    return km.client.request("DELETE", f"/{kind}/{entity_id}/consumers", json=body, headers=headers)


def test_a_consumer_is_registered_listed_and_removed(km):
    sid = make_secret(km)

    first = add(km, "secrets", sid)
    assert first.status_code == 201 and first.json()["service"] == "block-store" and first.json()["creator_id"] == "u1"
    again = add(km, "secrets", sid)
    assert again.status_code == 200 and again.json()["id"] == first.json()["id"]   # the same use twice is one consumer
    listed = km.client.get(f"/secrets/{sid}/consumers", headers=CREATOR).json()
    assert [(c["service"], c["resource_type"], c["resource_id"], c["resource_url"]) for c in listed] == [("block-store", "volume", "vol-1", "http://x/volumes/vol-1")]

    assert remove(km, "secrets", sid).status_code == 204
    assert km.client.get(f"/secrets/{sid}/consumers", headers=CREATOR).json() == []
    assert remove(km, "secrets", sid).status_code == 404


def test_the_same_works_for_containers(km):
    cid = make_container(km)

    assert add(km, "containers", cid).status_code == 201
    assert len(km.client.get(f"/containers/{cid}/consumers", headers=CREATOR).json()) == 1
    assert remove(km, "containers", cid).status_code == 204


def test_a_secret_in_use_is_not_deleted_unless_an_admin_forces_it(km):
    sid = make_secret(km)
    add(km, "secrets", sid)

    refused = km.client.delete(f"/secrets/{sid}", headers=CREATOR)
    assert refused.status_code == 409 and "1 consumer" in refused.json()["detail"]
    member = km.client.delete(f"/secrets/{sid}?force=true", headers=CREATOR)
    assert member.status_code == 403 and member.json() == {"detail": "Policy does not allow key-manager:secret:force-delete"}
    assert km.client.get(f"/secrets/{sid}", headers=CREATOR).status_code == 200

    assert km.client.delete(f"/secrets/{sid}?force=true", headers=ADMIN).status_code == 204
    with km.db.SessionLocal() as db:
        assert db.query(km.models.Consumer).count() == 0


def test_a_container_in_use_is_not_deleted_unless_an_admin_forces_it(km):
    cid = make_container(km)
    add(km, "containers", cid)

    assert km.client.delete(f"/containers/{cid}", headers=CREATOR).status_code == 409
    assert km.client.delete(f"/containers/{cid}?force=true", headers=CREATOR).json() == {"detail": "Policy does not allow key-manager:container:force-delete"}
    assert km.client.delete(f"/containers/{cid}?force=true", headers=ADMIN).status_code == 204


def test_force_on_something_not_in_use_needs_no_admin(km):
    sid = make_secret(km)

    assert km.client.delete(f"/secrets/{sid}?force=true", headers=CREATOR).status_code == 204


def test_consumers_follow_the_read_rules(km):
    sid = make_secret(km)
    assert add(km, "secrets", sid, headers=OUTSIDER).status_code == 404
    km.client.put(f"/secrets/{sid}/acl", json={"read": {"users": ["u2"], "project-access": False}}, headers=CREATOR)

    assert add(km, "secrets", sid, headers=OUTSIDER).status_code == 201   # a user the secret was shared with may say it uses it
    assert add(km, "secrets", sid, headers=COLLEAGUE).status_code == 404
    assert km.client.get(f"/secrets/{sid}/consumers", headers=COLLEAGUE).status_code == 404


def test_the_internal_delete_ignores_consumers(km):
    sid = make_secret(km)
    add(km, "secrets", sid)

    assert km.client.delete(f"/internal/secrets/{sid}", headers=INTERNAL).status_code == 204
    with km.db.SessionLocal() as db:
        assert db.query(km.models.Consumer).count() == 0


def test_a_bad_consumer_is_refused_and_the_number_is_limited(km):
    sid = make_secret(km)

    for bad in ({}, {**USE, "service": ""}, {**USE, "resource_id": "x" * 129}, {**USE, "resource_url": "x" * 513}):
        assert add(km, "secrets", sid, bad).status_code == 422
    for i in range(100):
        assert add(km, "secrets", sid, {**USE, "resource_id": f"v{i}"}).status_code == 201
    assert add(km, "secrets", sid, {**USE, "resource_id": "one-too-many"}).status_code == 409
