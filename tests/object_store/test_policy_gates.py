"""Every route of object-store that needs a login is gated by the central policy, but for the reads of bucket types."""
import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import optional_auth, require_auth
from tests.gates import assert_gated, route_actions
from tests.stack import fresh_service

EXPECTED = {
    ("POST", "/admin/bucket-types"): "object-store:bucket-type:create",
    ("PATCH", "/admin/bucket-types/{ref}"): "object-store:bucket-type:update",
    ("DELETE", "/admin/bucket-types/{ref}"): "object-store:bucket-type:delete",
}
ROUTES = [(method, path, action) for (method, path), action in EXPECTED.items()]
MEMBERS = {
    ("POST", "/buckets"): "object-store:bucket:create",
    ("GET", "/buckets"): "object-store:bucket:list",
    ("GET", "/buckets/{name}"): "object-store:bucket:show",
    ("PATCH", "/buckets/{name}"): "object-store:bucket:update",
    ("DELETE", "/buckets/{name}"): "object-store:bucket:delete",
    ("GET", "/buckets/{name}/lifecycle"): "object-store:bucket:show",
    ("PUT", "/buckets/{name}/lifecycle"): "object-store:bucket:update",
    ("DELETE", "/buckets/{name}/lifecycle"): "object-store:bucket:update",
    ("GET", "/usage"): "object-store:bucket:list",
    ("GET", "/buckets/{name}/acl"): "object-store:acl:show",
    ("PUT", "/buckets/{name}/acl"): "object-store:acl:set",
    ("DELETE", "/buckets/{name}/acl"): "object-store:acl:set",
    ("POST", "/buckets/{name}/signed-urls"): "object-store:signed-url:create",   # also object-store:object:get or :put
    ("DELETE", "/buckets/{name}/signed-urls"): "object-store:signed-url:revoke",
    ("PUT", "/buckets/{name}/objects/{key:path}"): "object-store:object:put",
    ("PATCH", "/buckets/{name}/objects/{key:path}"): "object-store:object:update",
    ("DELETE", "/buckets/{name}/objects/{key:path}"): "object-store:object:delete",   # with a version_id also object-store:version:delete
    ("GET", "/buckets/{name}/versions"): "object-store:version:list",
    ("POST", "/buckets/{name}/versions/{version_id}/restore"): "object-store:version:restore",
    ("GET", "/buckets/{name}/uploads"): "object-store:object:list",
    ("GET", "/buckets/{name}/uploads/{upload_id}"): "object-store:object:list",
    ("POST", "/buckets/{name}/uploads"): "object-store:object:put",
    ("PUT", "/buckets/{name}/uploads/{upload_id}/parts/{number}"): "object-store:object:put",
    ("POST", "/buckets/{name}/uploads/{upload_id}/complete"): "object-store:object:put",
    ("DELETE", "/buckets/{name}/uploads/{upload_id}"): "object-store:object:put",
}
BUCKET_TYPE = {"name": "fs", "driver": "filesystem", "config": {"root": "/tmp/cloudx-test-unused"}}


@pytest.fixture
def store(monkeypatch, tmp_path, pfile):
    m = fresh_service("object_store", monkeypatch, tmp_path)
    monkeypatch.setattr(m.dns_names, "register", lambda *a, **k: None)
    m.who = {"sub": "u", "role": "admin", "project_id": "p1", "domain_admin": False}
    m.app = m.main.app
    m.app.dependency_overrides[require_auth] = m.app.dependency_overrides[optional_auth] = lambda: m.who
    m.client = TestClient(m.app, raise_server_exceptions=False)
    return m


def test_each_gated_route_has_its_action(store):
    found = {key: action for key, action in route_actions(store.app).items() if action.startswith("object-store:")}

    assert found == {**EXPECTED, **MEMBERS}


def test_member_domain_admin_and_reader_are_refused_and_admin_is_not(store):
    assert_gated(store.app, store.who, ROUTES)


def test_admin_creates_and_deletes_a_bucket_type_without_a_server_error(store):
    created = store.client.post("/admin/bucket-types", json=BUCKET_TYPE)
    assert created.status_code == 201, created.text

    assert store.client.delete(f"/admin/bucket-types/{created.json()['id']}").status_code == 204


def test_a_member_still_reads_bucket_types(store):
    store.client.post("/admin/bucket-types", json=BUCKET_TYPE)
    store.who["role"] = "member"

    listed = store.client.get("/admin/bucket-types")
    assert listed.status_code == 200
    assert [bt["config"] for bt in listed.json()["bucket_types"]] == [{}]  # the config stays admin-only


def test_a_policy_file_can_close_bucket_type_create_for_admins(store, pfile):
    assert store.client.post("/admin/bucket-types", json=BUCKET_TYPE).status_code == 201

    pfile.write('"object-store:bucket-type:create": "!"\n')

    r = store.client.post("/admin/bucket-types", json={**BUCKET_TYPE, "name": "fs2"})
    assert r.status_code == 403
    assert r.json() == {"detail": "Policy does not allow object-store:bucket-type:create"}


def test_reading_objects_follows_the_policy_but_a_public_bucket_stays_public(store, pfile, tmp_path):
    store.client.post("/admin/bucket-types", json={**BUCKET_TYPE, "config": {"root": str(tmp_path / "o")}})
    store.who["role"] = "member"
    for name, visibility in (("mine", "private"), ("open", "public-read")):
        store.client.post("/buckets", json={"name": name, "visibility": visibility})
        assert store.client.put(f"/buckets/{name}/objects/k", content=b"x").status_code == 200
    pfile.write('"object-store:object:get": "!"\n"object-store:object:list": "!"\n')

    for path in ("objects/k", "objects"):
        assert store.client.get(f"/buckets/mine/{path}").status_code == 403
        assert store.client.get(f"/buckets/open/{path}").status_code == 200
