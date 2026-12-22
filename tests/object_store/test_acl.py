"""A bucket that its project shares with other projects and users, by its id."""
import pytest

from tests.object_store.test_isolation import anonymous, as_project, create, store, sweep  # noqa: F401


@pytest.fixture
def shared(store):  # noqa: F811
    """Bucket `photos` of project a with the object `k`; `store.bid` is its id."""
    create(store)
    store.bid = store.client.get("/buckets/photos").json()["id"]
    assert store.client.put("/buckets/photos/objects/k", content=b"of a").status_code == 200
    return store


def grant(s, **acl):
    r = s.client.put("/buckets/photos/acl", json=acl)
    assert r.status_code == 200, r.text
    return r.json()


def as_user(s, user, project="b"):
    s.who.clear()
    s.who.update(role="member", project_id=project, sub=user)


def url(s, key="k"):
    return f"/buckets/{s.bid}/objects/{key}"


def test_a_new_bucket_is_for_its_project_only(shared):
    assert shared.client.get("/buckets/photos/acl").json() == {"read": {"projects": [], "users": []}, "write": {"projects": [], "users": []}}
    as_project(shared, "b")
    assert shared.client.get(url(shared)).status_code == 404


def test_a_project_that_may_read_reads_and_lists_but_changes_nothing(shared):
    assert grant(shared, read={"projects": ["b"]})["read"] == {"projects": ["b"], "users": []}
    as_project(shared, "b")

    assert shared.client.get(url(shared)).content == b"of a"
    assert [o["key"] for o in shared.client.get(f"/buckets/{shared.bid}/objects").json()["objects"]] == ["k"]
    assert shared.client.put(url(shared), content=b"no").status_code == 403
    assert shared.client.patch(url(shared), json={"metadata": {}}).status_code == 403
    assert shared.client.delete(url(shared)).status_code == 403
    assert shared.client.post(f"/buckets/{shared.bid}/uploads", json={"key": "k"}).status_code == 403
    assert shared.client.get("/buckets/photos/objects/k").status_code == 404, "the name is that of a bucket of project a only"


def test_a_project_that_may_write_writes_but_does_not_read(shared):
    grant(shared, write={"projects": ["b"]})
    as_project(shared, "b")

    assert shared.client.put(url(shared, "new"), content=b"of b").status_code == 200
    up = shared.client.post(f"/buckets/{shared.bid}/uploads", json={"key": "parts"}).json()["id"]
    assert shared.client.put(f"/buckets/{shared.bid}/uploads/{up}/parts/1", content=b"p").status_code == 200
    assert shared.client.get(f"/buckets/{shared.bid}/uploads/{up}").json()["part_count"] == 1
    assert shared.client.post(f"/buckets/{shared.bid}/uploads/{up}/complete").status_code == 200
    assert shared.client.patch(url(shared, "new"), json={"content_type": "text/x"}).status_code == 200
    assert shared.client.delete(url(shared, "k")).status_code == 200
    assert shared.client.get(url(shared, "new")).status_code == 404
    assert shared.client.get(f"/buckets/{shared.bid}/objects").status_code == 404
    assert shared.client.get(f"/buckets/{shared.bid}/uploads").status_code == 404
    as_project(shared, "a")
    assert [o["key"] for o in shared.client.get("/buckets/photos/objects").json()["objects"]] == ["new", "parts"]


def test_a_user_keeps_their_access_in_every_project(shared):
    grant(shared, read={"users": ["u1"]})
    for project in ("b", "c"):
        as_user(shared, "u1", project)
        assert shared.client.get(url(shared)).status_code == 200
    as_user(shared, "u2")
    assert shared.client.get(url(shared)).status_code == 404


def test_old_versions_and_the_settings_stay_with_the_project_of_the_bucket(shared):
    shared.client.patch("/buckets/photos", json={"versioning": "enabled"})
    shared.client.put("/buckets/photos/objects/k", content=b"newer")
    old = shared.client.get("/buckets/photos/versions").json()["versions"][1]["version_id"]
    everything = {"projects": ["b"]}
    grant(shared, read=everything, write=everything)
    as_project(shared, "b")

    b = f"/buckets/{shared.bid}"
    assert shared.client.get(f"{b}/versions").status_code == 404
    assert shared.client.get(url(shared), params={"version_id": old}).status_code == 404
    assert shared.client.delete(url(shared), params={"version_id": old}).status_code == 404
    assert shared.client.post(f"{b}/versions/{old}/restore").status_code == 404
    assert shared.client.patch(b, json={"visibility": "public-read"}).status_code == 404
    assert shared.client.delete(b, params={"force": True}).status_code == 404
    for path in ("acl", "lifecycle"):
        assert shared.client.get(f"{b}/{path}").status_code == 404
        assert shared.client.put(f"{b}/{path}", json={"rules": []} if path == "lifecycle" else {}).status_code == 404


def test_a_copy_needs_read_on_the_source_and_write_on_the_target(shared):
    grant(shared, read={"projects": ["b"]})
    as_project(shared, "b")
    create(shared)
    assert shared.client.put("/buckets/photos/objects/mine", headers={"X-Copy-From": f"{shared.bid}/k"}).status_code == 200
    assert shared.client.get("/buckets/photos/objects/mine").content == b"of a"
    assert shared.client.put(url(shared, "x"), headers={"X-Copy-From": "photos/mine"}).status_code == 403

    as_project(shared, "a")
    grant(shared, write={"projects": ["b"]})
    as_project(shared, "b")
    assert shared.client.put(url(shared, "x"), headers={"X-Copy-From": "photos/mine"}).status_code == 200
    assert shared.client.put("/buckets/photos/objects/mine2", headers={"X-Copy-From": f"{shared.bid}/k"}).status_code == 404


def test_what_is_shared_with_me_is_listed_with_what_i_may_do(shared):
    grant(shared, read={"projects": ["b"], "users": ["u1"]}, write={"users": ["u1"]})
    as_project(shared, "b")
    assert shared.client.get("/buckets").json()["buckets"] == []
    [b] = shared.client.get("/buckets", params={"shared": True}).json()["buckets"]
    assert (b["id"], b["name"], b["project_id"], b["access"]) == (shared.bid, "photos", "a", ["read"])
    assert "size_bytes" not in b
    assert shared.client.get(f"/buckets/{shared.bid}").json() == b
    as_user(shared, "u1")
    assert shared.client.get("/buckets", params={"shared": True}).json()["buckets"][0]["access"] == ["read", "write"]
    as_project(shared, "a")
    assert shared.client.get("/buckets", params={"shared": True}).json()["buckets"] == [], "one's own bucket is not shared with oneself"


def test_ones_own_bucket_comes_before_a_shared_one_with_that_id(shared):
    grant(shared, read={"projects": ["b"]})
    as_project(shared, "b")
    assert shared.client.post("/buckets", json={"name": shared.bid}).status_code == 201
    assert shared.client.get(f"/buckets/{shared.bid}").json()["project_id"] == "b"
    assert shared.client.get(url(shared)).status_code == 404


def test_the_list_is_replaced_as_a_whole_and_taken_back(shared):
    grant(shared, read={"projects": ["b", "b", " c "]}, write={"users": ["u"]})
    assert shared.client.get("/buckets/photos/acl").json() == {"read": {"projects": ["b", "c"], "users": []}, "write": {"projects": [], "users": ["u"]}}
    assert grant(shared, read={"projects": ["c"]})["write"] == {"projects": [], "users": []}
    as_project(shared, "b")
    assert shared.client.get(url(shared)).status_code == 404
    as_project(shared, "a")
    assert shared.client.delete("/buckets/photos/acl").status_code == 204
    as_project(shared, "c")
    assert shared.client.get(url(shared)).status_code == 404


@pytest.mark.parametrize("acl", [{"read": {"projects": [""]}}, {"read": {"projects": ["x" * 65]}}, {"read": {"projects": [str(i) for i in range(101)]}},
                                 {"admin": {"projects": ["b"]}}, {"read": {"groups": ["g"]}}])
def test_a_list_that_makes_no_sense_is_refused(shared, acl):
    assert shared.client.put("/buckets/photos/acl", json=acl).status_code == 422


def test_without_a_login_or_a_project_nothing_is_shared(shared):
    grant(shared, read={"projects": ["b"], "users": ["u1"]})
    anonymous(shared)
    assert shared.client.get(url(shared)).status_code == 401
    shared.who.update(role="member", scope_type="unscoped")
    assert shared.client.get(url(shared)).status_code == 404


def test_a_deleted_bucket_takes_its_list_along(shared):
    grant(shared, read={"projects": ["b"]})
    assert shared.client.delete("/buckets/photos", params={"force": True}).status_code == 200
    with shared.SessionLocal() as db:
        assert db.query(shared.models.Grant).count() == 0
