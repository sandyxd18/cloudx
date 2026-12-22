"""Buckets and bucket types: deletion, the address of a bucket, the default type, the secret of an S3 type, and what is left in the backend."""
from datetime import datetime, timedelta

import pytest
from shared import catalog

from tests.object_store.test_isolation import create, put, store, sweep  # noqa: F401


@pytest.fixture
def admin(store):  # noqa: F811
    store.who.update(role="admin", sub="adm")
    return store


def test_a_bucket_with_objects_is_deleted_only_on_request(store):  # noqa: F811
    create(store)
    put(store, "k", b"x")

    r = store.client.delete("/buckets/photos")
    assert r.status_code == 409 and "force" in r.json()["detail"]
    assert store.client.get("/buckets/photos/objects/k").content == b"x"
    assert store.client.delete("/buckets/photos?force=true").status_code == 200
    assert store.client.get("/buckets/photos").status_code == 404


def test_the_address_of_a_bucket(store, monkeypatch):  # noqa: F811
    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": f"http://{service}.{interface}:8007/")
    create(store)
    assert store.client.get("/buckets/photos").json()["endpoint_url"] == "http://object-store.public:8007/buckets/photos/objects/"
    monkeypatch.setenv("GATEWAY_BASE_URL", "https://cloud.example/")
    assert store.client.get("/buckets/photos").json()["endpoint_url"] == "https://cloud.example/storage/photos/"


def test_a_catalog_that_does_not_answer_does_not_hide_the_buckets(store, monkeypatch):  # noqa: F811
    def down(*a, **k):
        raise catalog.CatalogError("down")
    monkeypatch.setattr(catalog, "url", down)
    create(store)
    assert store.client.get("/buckets").json()["buckets"][0]["endpoint_url"] is None


def test_content_the_backend_does_not_delete_is_tried_again(store, monkeypatch):  # noqa: F811
    create(store)
    put(store, "k", b"x")
    driver = store.drivers.FilesystemDriver
    real = driver.delete_object

    def broken(*a):
        raise OSError("backend down")
    monkeypatch.setattr(driver, "delete_object", broken)
    assert store.client.delete("/buckets/photos?force=true").status_code == 200
    sweep(store)
    with store.SessionLocal() as db:
        rows = db.query(store.Garbage).all()
        assert [(r.backend_key is None, r.attempts) for r in rows] == [(False, 1), (True, 0)]   # the bucket waits for its content
        assert "backend down" in rows[0].last_error and rows[0].not_before > datetime.utcnow()

    monkeypatch.setattr(driver, "delete_object", real)
    sweep(store)
    assert list(store.root.iterdir()) == []


def test_the_grace_period_of_replaced_content_and_the_day_of_an_upload(store):  # noqa: F811
    create(store)
    put(store, "k", b"1")
    put(store, "k", b"2")
    with store.SessionLocal() as db:
        store.sweeper.collect_garbage(db)
        assert db.query(store.Garbage).count() == 1
        slot = store.storage.reserve(db, db.query(store.Bucket).one())
        assert db.get(store.Garbage, slot.id).not_before > datetime.utcnow() + timedelta(hours=23)


# ── bucket types ─────────────────────────────────────────────────────────────

def add_type(s, name, **more):
    return s.client.post("/admin/bucket-types", json={"name": name, "driver": "filesystem", "config": {"root": str(s.root)}, **more})


def test_the_default_type_is_used_and_there_is_one(admin):
    new = add_type(admin, "new", is_default=True).json()
    types = {t["name"]: t["is_default"] for t in admin.client.get("/admin/bucket-types").json()["bucket_types"]}
    assert types == {"fs": False, "new": True}
    create(admin)
    assert admin.client.get("/buckets/photos").json()["bucket_type_id"] == new["id"]
    assert admin.client.patch("/admin/bucket-types/fs", json={"is_default": True}).json()["is_default"] is True
    assert admin.client.get("/admin/bucket-types/new").json()["is_default"] is False


def test_the_first_type_is_the_default(admin):
    admin.client.delete("/admin/bucket-types/fs")
    assert add_type(admin, "first").json()["is_default"] is True
    assert add_type(admin, "second").json()["is_default"] is False


def test_a_bucket_names_its_type_by_name_or_id(admin):
    add_type(admin, "slow")
    r = admin.client.post("/buckets", json={"name": "photos", "bucket_type_id": "slow"})
    assert r.status_code == 201 and r.json()["bucket_type"]["name"] == "slow"


S3 = {"endpoint_url": "http://127.0.0.1:9", "access_key": "ak", "secret_key": "very-secret"}


def test_the_secret_of_a_type_is_never_shown_and_can_be_changed(admin):
    made = admin.client.post("/admin/bucket-types", json={"name": "s3", "driver": "s3", "config": S3})
    changed = admin.client.patch("/admin/bucket-types/s3", json={"config": {"region": "eu", "secret_key": "newer-secret"}})
    shown = admin.client.get("/admin/bucket-types/s3")
    listed = admin.client.get("/admin/bucket-types")
    for r in (made, changed, shown, listed):
        assert r.status_code < 300 and "very-secret" not in r.text and "newer-secret" not in r.text
    assert shown.json()["config"]["access_key"] == "ak" and shown.json()["config"]["region"] == "eu"
    back = admin.client.patch("/admin/bucket-types/s3", json={"config": shown.json()["config"]})   # what was shown, sent back
    assert back.status_code == 200
    with admin.SessionLocal() as db:
        assert "newer-secret" in db.query(admin.BucketType).filter_by(name="s3").one().config


@pytest.mark.parametrize("config", [{}, {"endpoint_url": "http://x"}])
def test_an_s3_type_without_its_settings_is_refused(admin, config):
    assert admin.client.post("/admin/bucket-types", json={"name": "s3", "driver": "s3", "config": config}).status_code == 400


def test_a_type_goes_with_what_its_deleted_buckets_left(admin, monkeypatch):
    create(admin)
    put(admin, "k", b"x")
    assert admin.client.delete("/admin/bucket-types/fs").status_code == 409
    admin.client.delete("/buckets/photos?force=true")
    driver = admin.drivers.FilesystemDriver
    real = driver.delete_object
    monkeypatch.setattr(driver, "delete_object", lambda *a: (_ for _ in ()).throw(OSError("down")))
    r = admin.client.delete("/admin/bucket-types/fs")
    assert r.status_code == 409 and "force" in r.json()["detail"]
    monkeypatch.setattr(driver, "delete_object", real)
    assert admin.client.delete("/admin/bucket-types/fs").status_code == 204
    assert list(admin.root.iterdir()) == []


def test_a_type_whose_backend_is_gone_can_be_deleted_by_force(admin, monkeypatch):
    create(admin)
    admin.client.delete("/buckets/photos")
    monkeypatch.setattr(admin.drivers.FilesystemDriver, "delete_bucket", lambda *a: (_ for _ in ()).throw(OSError("down")))
    assert admin.client.delete("/admin/bucket-types/fs?force=true").status_code == 204
    with admin.SessionLocal() as db:
        assert db.query(admin.Garbage).count() == 0
