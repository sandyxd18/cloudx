"""How much a bucket, its project and the domain of that may hold. Nothing that is there is ever deleted for it."""
import pytest

from tests.object_store.test_isolation import as_project, create, store, sweep  # noqa: F401
from tests.object_store.test_objects import URL, bucket, files, put

GIB = 1024 ** 3


@pytest.fixture
def b(store, monkeypatch):  # noqa: F811
    """`store.limits` is what auth-api answers."""
    store.limits = {}

    class Answer:
        def raise_for_status(self): pass
        def json(self): return store.limits
    monkeypatch.setattr(store.quota.requests, "get", lambda url, **kw: Answer())
    monkeypatch.setattr(store.quota, "GIB", 100)   # a "GiB" of 100 bytes
    create(store)
    return store


def limit(s, **limits):
    r = s.client.patch("/buckets/photos", json=limits)
    assert r.status_code == 200, r.text
    return r.json()


def test_a_bucket_has_no_limit_until_it_gets_one_and_null_takes_it_away(b):
    assert (bucket(b)["max_bytes"], bucket(b)["max_objects"]) == (None, None)
    assert limit(b, max_bytes=10, max_objects=2)["max_bytes"] == 10
    assert limit(b, max_bytes=None)["max_objects"] == 2
    assert bucket(b)["max_bytes"] is None
    assert b.client.patch("/buckets/photos", json={"max_bytes": -1}).status_code == 422
    assert b.client.patch("/buckets/photos", json={}).status_code == 422
    assert b.client.patch("/buckets/photos", json={"visibility": None}).status_code == 422


def test_an_object_that_does_not_fit_is_refused_and_leaves_nothing(b):
    limit(b, max_bytes=10)
    assert put(b, "a", b"x" * 6).status_code == 200
    r = put(b, "b", b"x" * 5)
    assert r.status_code == 413 and "max_bytes" in r.json()["detail"]
    assert put(b, "b", b"x" * 4).status_code == 200
    sweep(b)
    assert (bucket(b)["size_bytes"], len(files(b))) == (10, 2)


def test_a_body_of_unknown_length_is_cut_off_at_the_limit(b):
    limit(b, max_bytes=10)
    sent = []

    def pieces():
        for i in range(100):
            sent.append(i)
            yield b"x" * 5
    assert b.client.put(f"{URL}/k", content=pieces()).status_code == 413
    sweep(b)
    assert files(b) == [] and bucket(b)["size_bytes"] == 0


def test_the_content_that_is_replaced_makes_room(b):
    limit(b, max_bytes=10, max_objects=1)
    assert put(b, "k", b"x" * 9).status_code == 200
    assert put(b, "k", b"y" * 10).status_code == 200
    assert put(b, "k", b"y" * 11).status_code == 413
    assert b.client.get(f"{URL}/k").content == b"y" * 10


def test_old_versions_count(b):
    b.client.patch("/buckets/photos", json={"versioning": "enabled"})
    limit(b, max_bytes=10)
    assert put(b, "k", b"x" * 6).status_code == 200
    assert put(b, "k", b"y" * 5).status_code == 413
    assert put(b, "k", b"y" * 4).status_code == 200


def test_parts_count_and_completing_them_does_not_count_twice(b):
    limit(b, max_bytes=10)
    up = b.client.post("/buckets/photos/uploads", json={"key": "k"}).json()["id"]
    part = lambda n, size: b.client.put(f"/buckets/photos/uploads/{up}/parts/{n}", content=b"x" * size).status_code  # noqa: E731
    assert [part(1, 6), part(2, 5), part(2, 4), part(1, 6)] == [200, 413, 200, 200]
    assert b.client.post(f"/buckets/photos/uploads/{up}/complete").status_code == 200
    assert bucket(b)["size_bytes"] == 10


def test_the_number_of_objects(b):
    limit(b, max_objects=1)
    assert put(b, "a").status_code == 200
    r = put(b, "b")
    assert r.status_code == 413 and "max_objects" in r.json()["detail"]
    up = b.client.post("/buckets/photos/uploads", json={"key": "c"}).json()["id"]
    b.client.put(f"/buckets/photos/uploads/{up}/parts/1", content=b"x")
    assert b.client.post(f"/buckets/photos/uploads/{up}/complete").status_code == 413
    assert b.client.delete(f"{URL}/a").status_code == 200
    assert b.client.post(f"/buckets/photos/uploads/{up}/complete").status_code == 200, "the refused one is still there"


def test_restoring_a_deleted_object_counts_but_deleting_is_never_refused(b):
    b.client.patch("/buckets/photos", json={"versioning": "enabled"})
    put(b, "a")
    old = b.client.get("/buckets/photos/versions").json()["versions"][0]["version_id"]
    marker = b.client.delete(f"{URL}/a").json()["delete_marker"]
    put(b, "b")
    limit(b, max_objects=1)
    assert b.client.post(f"/buckets/photos/versions/{old}/restore").status_code == 413
    assert b.client.delete(f"{URL}/a", params={"version_id": marker}).status_code == 200


def test_a_limit_below_what_is_there_deletes_nothing_and_lets_go(b):
    put(b, "a", b"x" * 10)
    limit(b, max_bytes=5, max_objects=0)
    assert b.client.get(f"{URL}/a").status_code == 200
    assert put(b, "a", b"x" * 9).status_code == 200, "smaller than before"
    assert put(b, "b", b"").status_code == 413
    assert b.client.patch(f"{URL}/a", json={"metadata": {"a": "b"}}).status_code == 200
    assert b.client.delete(f"{URL}/a").status_code == 200


def test_the_project_has_one_limit_over_all_its_buckets(b):
    b.limits = {"max_object_gb": 1}
    assert b.client.post("/buckets", json={"name": "second"}).status_code == 201
    assert b.client.put("/buckets/second/objects/k", content=b"x" * 60).status_code == 200
    r = put(b, "k", b"x" * 41)
    assert r.status_code == 413 and "max_object_gb" in r.json()["detail"]
    assert put(b, "k", b"x" * 40).status_code == 200
    as_project(b, "other")
    create(b)
    assert put(b, "k", b"x" * 100).status_code == 200


def test_the_limit_is_that_of_the_project_of_the_bucket_not_of_the_writer(b, monkeypatch):
    b.client.put("/buckets/photos/acl", json={"write": {"projects": ["b"]}})
    bid, asked = bucket(b)["id"], []
    monkeypatch.setattr(b.quota, "limits_of", lambda project: asked.append(project) or {})
    as_project(b, "b")
    assert b.client.put(f"/buckets/{bid}/objects/k", content=b"x").status_code == 200
    assert asked == ["a"]


def test_the_domain_has_a_limit_over_its_projects(b):
    b.limits = {"max_object_gb": 5, "domain": {"domain_id": "d", "project_ids": ["a", "b"], "caps": {"max_object_gb": 1, "max_buckets": 2}}}
    assert put(b, "k", b"x" * 60).status_code == 200
    as_project(b, "b")
    create(b)
    assert put(b, "k", b"x" * 41).status_code == 413
    r = b.client.post("/buckets", json={"name": "third"})
    assert r.status_code == 413 and "max_buckets" in r.json()["detail"]


def test_the_number_of_buckets(b):
    b.limits = {"max_buckets": 1}
    r = b.client.post("/buckets", json={"name": "second"})
    assert r.status_code == 413 and "max_buckets" in r.json()["detail"]
    sweep(b)
    assert len([p for p in b.root.iterdir() if p.is_dir()]) == 1


def test_without_an_answer_of_auth_api_only_the_limits_of_the_bucket_hold(b, monkeypatch):
    def gone(url, **kw):
        raise b.quota.requests.ConnectionError("no route")
    monkeypatch.setattr(b.quota.requests, "get", gone)
    limit(b, max_bytes=10)
    assert put(b, "k", b"x" * 10).status_code == 200
    assert put(b, "l", b"x").status_code == 413


def test_what_a_project_uses_and_may_use(b):
    b.limits = {"max_object_gb": 1, "max_buckets": 7}
    put(b, "k", b"x" * 30)
    assert b.client.get("/usage").json() == {"project_id": "a", "buckets": 1, "max_buckets": 7, "objects": 1, "bytes": 30, "max_bytes": 100}
    b.limits = {}
    assert b.client.get("/usage").json()["max_bytes"] is None
