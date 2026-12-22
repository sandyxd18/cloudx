"""A bucket is its project's own storage, whatever other buckets are called."""
import pytest
from fastapi.testclient import TestClient

from shared.auth_middleware import optional_auth, require_auth
from tests.stack import fresh_service


@pytest.fixture
def store(monkeypatch, tmp_path):
    m = fresh_service("object_store", monkeypatch, tmp_path)
    monkeypatch.setattr(m.dns_names, "register", lambda *a, **k: None)
    monkeypatch.setattr(m.dns_names, "unregister", lambda *a, **k: None)
    m.root = tmp_path / "objects"
    with m.SessionLocal() as db:
        db.add(m.BucketType(id="fs", name="fs", driver="filesystem", config=f'{{"root": "{m.root}"}}', is_default=True))
        db.commit()
    m.who = {"role": "member", "project_id": "a"}
    app = m.main.app
    app.dependency_overrides[require_auth] = lambda: m.who
    app.dependency_overrides[optional_auth] = lambda: m.who or None
    m.client = TestClient(app, client=("203.0.113.9", 50000))   # not an address of the cloud
    return m


def sweep(store):
    """The sweeper's work, without its grace period."""
    with store.SessionLocal() as db:
        while store.sweeper.collect_garbage(db, ignore_grace=True) == store.sweeper.BATCH:
            pass


def as_project(store, project):
    store.who.clear()
    store.who.update(role="member", project_id=project)


def anonymous(store):
    store.who.clear()


def create(store, visibility="private"):
    r = store.client.post("/buckets", json={"name": "photos", "visibility": visibility})
    assert r.status_code == 201, r.text


def put(store, key, body):
    return store.client.put(f"/buckets/photos/objects/{key}", files={"file": (key, body)}).status_code


def get(store, key):
    r = store.client.get(f"/buckets/photos/objects/{key}")
    return r.content if r.status_code == 200 else r.status_code


def old_bucket(store, project, *keys):
    """A bucket of 1.0.25 or older: its backend bucket has the name the tenant gave it."""
    (store.root / "photos").mkdir(parents=True, exist_ok=True)
    with store.SessionLocal() as db:
        b = store.Bucket(name="photos", project_id=project, bucket_type_id="fs")
        db.add(b)
        db.flush()
        for key in keys:
            (store.root / "photos" / key).write_bytes(project.encode())
            db.add(store.ObjectMeta(bucket_id=b.id, key=key, size=1))
        db.commit()


@pytest.fixture
def two_buckets(store):
    create(store)
    assert put(store, "k", b"of a") == 200
    as_project(store, "b")
    create(store)
    return store


def test_a_bucket_of_the_same_name_does_not_read_the_other_projects_objects(two_buckets):
    assert get(two_buckets, "k") == 404


def test_a_bucket_of_the_same_name_does_not_overwrite_the_other_projects_objects(two_buckets):
    assert put(two_buckets, "k", b"of b") == 200

    assert get(two_buckets, "k") == b"of b"
    as_project(two_buckets, "a")
    assert get(two_buckets, "k") == b"of a"


def test_deleting_a_bucket_of_the_same_name_leaves_the_other_projects_objects(two_buckets):
    assert two_buckets.client.delete("/buckets/photos").status_code == 200
    sweep(two_buckets)

    as_project(two_buckets, "a")
    assert get(two_buckets, "k") == b"of a"


def test_a_bucket_that_already_exists_in_the_backend_is_not_taken_over(store):
    (store.root / "photos").mkdir(parents=True)
    (store.root / "photos" / "backup").write_bytes(b"not a tenant's")

    create(store)

    assert get(store, "backup") == 404
    store.client.delete("/buckets/photos")
    sweep(store)
    assert (store.root / "photos" / "backup").read_bytes() == b"not a tenant's"


def test_a_deleted_bucket_leaves_nothing_in_the_backend(store):
    create(store)
    put(store, "k", b"x")

    store.client.delete("/buckets/photos?force=true")
    sweep(store)

    assert list(store.root.iterdir()) == []


def test_a_bucket_from_before_the_upgrade_keeps_its_objects(store):
    old_bucket(store, "a", "k")

    assert get(store, "k") == b"a"
    assert put(store, "new", b"n") == 200
    assert get(store, "new") == b"n"
    assert store.client.delete("/buckets/photos?force=true").status_code == 200
    sweep(store)
    assert not (store.root / "photos").exists()


def test_buckets_that_shared_storage_before_the_upgrade_read_only_their_own_objects(store):
    old_bucket(store, "a", "of-a")
    old_bucket(store, "b", "of-b")

    as_project(store, "b")

    assert get(store, "of-a") == 404
    assert get(store, "of-b") == b"b"


def test_buckets_that_shared_storage_before_the_upgrade_do_not_overwrite_each_other(store):
    old_bucket(store, "a", "of-a")
    old_bucket(store, "b")

    as_project(store, "b")

    assert put(store, "of-a", b"b") == 200
    assert get(store, "of-a") == b"b"
    as_project(store, "a")
    assert get(store, "of-a") == b"a"


def test_an_object_two_projects_stored_at_the_same_key_before_the_upgrade_is_not_served_to_either(store):
    old_bucket(store, "a", "k")
    old_bucket(store, "b", "k")

    for project in ("a", "b"):
        as_project(store, project)
        assert get(store, "k") == 409
        assert put(store, "k", b"new") == 409   # it would leave the other one with content that may not be its own


def test_deleting_the_object_of_one_project_leaves_the_one_the_other_holds_at_that_key(store):
    old_bucket(store, "a", "k")
    old_bucket(store, "b", "k")
    as_project(store, "a")

    assert store.client.delete("/buckets/photos/objects/k").status_code == 200
    sweep(store)

    as_project(store, "b")
    assert get(store, "k") == b"b"


def test_deleting_a_bucket_that_shared_storage_before_the_upgrade_leaves_the_others_objects(store):
    old_bucket(store, "a", "of-a")
    old_bucket(store, "b", "of-b")
    as_project(store, "b")

    assert store.client.delete("/buckets/photos?force=true").status_code == 200
    sweep(store)

    assert not (store.root / "photos" / "of-b").exists()
    as_project(store, "a")
    assert get(store, "of-a") == b"a"


@pytest.mark.parametrize("first, second", [("public-read", "public-read"), ("private", "public-read")])
def test_an_anonymous_reader_gets_the_oldest_public_bucket_of_the_name(store, first, second):
    for project, visibility in (("a", first), ("b", second)):
        as_project(store, project)
        create(store, visibility)
        put(store, "k", project.encode())

    anonymous(store)

    assert get(store, "k") == (b"a" if first == "public-read" else b"b")


def test_deleting_an_object_a_bucket_does_not_hold_leaves_the_backend_alone(store):
    old_bucket(store, "a")
    (store.root / "photos" / "backup").write_bytes(b"not a tenant's")

    store.client.delete("/buckets/photos/objects/backup")
    sweep(store)

    assert (store.root / "photos" / "backup").exists()


def test_an_uploaded_page_is_sent_without_scripts(store):
    create(store, "public-read")
    store.client.put("/buckets/photos/objects/x.html", files={"file": ("x.html", b"<script>1</script>", "text/html")})
    r = store.client.get("/buckets/photos/objects/x.html")
    assert r.content == b"<script>1</script>" and r.headers["content-type"].startswith("text/html")
    assert r.headers["content-security-policy"] == "sandbox"
    assert r.headers["x-content-type-options"] == "nosniff"
