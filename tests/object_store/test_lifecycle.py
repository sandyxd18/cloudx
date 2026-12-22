"""Rules of a bucket that the sweeper carries out: old objects, old versions, uploads nobody finished."""
from datetime import timedelta

import pytest

from tests.object_store.test_isolation import create, store, sweep  # noqa: F401
from tests.object_store.test_objects import URL, bucket, files, put
from tests.object_store.test_uploads import UP, part, start
from tests.object_store.test_versions import shown, versioning

RULES = "/buckets/photos/lifecycle"


@pytest.fixture
def b(store):  # noqa: F811
    create(store)
    return store


def rules(s, *rows):
    r = s.client.put(RULES, json={"rules": list(rows)})
    assert r.status_code == 200, r.text
    return r.json()["rules"]


def older(s, model, days, **where):
    column = {"ObjectMeta": "created_at", "ObjectVersion": "retired_at", "Upload": "created_at"}[model]
    with s.SessionLocal() as db:
        for row in db.query(getattr(s.models, model)).filter_by(**where):
            setattr(row, column, getattr(row, column) - timedelta(days=days))
        db.commit()


def run(s):
    with s.SessionLocal() as db:
        s.sweeper.apply_lifecycle(db)
        s.sweeper.remove_stale_uploads(db)


def keys(s):
    return [o["key"] for o in s.client.get(URL).json()["objects"]]


def test_rules_are_kept_shown_and_removed(b):
    assert b.client.get(RULES).json() == {"rules": []}
    want = {"prefix": "log/", "expire_days": 30, "old_version_days": None, "abort_upload_days": None}
    assert rules(b, {"prefix": "log/", "expire_days": 30}) == [want] == b.client.get(RULES).json()["rules"]
    assert b.client.delete(RULES).status_code == 204 and b.client.get(RULES).json() == {"rules": []}


@pytest.mark.parametrize("rule", [{}, {"prefix": "a"}, {"expire_days": 0}, {"expire_days": 40000}, {"expire_days": 1, "typo": 1}])
def test_a_rule_that_does_nothing_or_is_wrong_is_refused(b, rule):
    assert b.client.put(RULES, json={"rules": [rule]}).status_code == 422


def test_a_bucket_has_at_most_100_rules(b):
    assert b.client.put(RULES, json={"rules": [{"expire_days": 1}] * 101}).status_code == 422


def test_old_objects_of_the_prefix_go(b, monkeypatch):
    monkeypatch.setattr(b.sweeper, "BATCH", 2)
    for key in ("log/1", "log/2", "log/3", "log/new", "log_1", "a"):
        put(b, key, b"12")
    older(b, "ObjectMeta", 31)
    put(b, "log/new", b"12")
    rules(b, {"prefix": "log/", "expire_days": 30})

    run(b)
    sweep(b)

    assert keys(b) == ["a", "log/new", "log_1"] and len(files(b)) == 3 and bucket(b)["size_bytes"] == 6


def test_an_object_is_not_removed_before_its_time(b):
    put(b, "k")
    older(b, "ObjectMeta", 29)
    rules(b, {"expire_days": 30})
    run(b)
    assert keys(b) == ["k"]


def test_an_expired_object_of_a_versioned_bucket_becomes_an_old_version_and_goes_later(b, monkeypatch):
    monkeypatch.setattr(b.sweeper, "BATCH", 1)
    versioning(b, "enabled")
    put(b, "k", b"1")
    put(b, "k", b"22")
    older(b, "ObjectMeta", 31)
    rules(b, {"expire_days": 30, "old_version_days": 10})
    run(b)
    assert shown(b) == [("k", 0, True, True), ("k", 2, False, False), ("k", 1, False, False)]

    older(b, "ObjectVersion", 11)
    rules(b, {"expire_days": 30, "old_version_days": 10})   # rules that are set are looked at again at once
    run(b)
    sweep(b)
    assert shown(b) == [] and files(b) == [] and bucket(b)["other_bytes"] == 0


def test_removing_old_versions_never_brings_one_back(b):
    versioning(b, "enabled")
    put(b, "k", b"1")
    b.client.delete(f"{URL}/k")
    older(b, "ObjectVersion", 11, is_marker=True)   # the clock of another controller: the marker looks older than what it hides
    rules(b, {"old_version_days": 10})
    run(b)
    assert keys(b) == [] and shown(b) == [("k", 0, True, True), ("k", 1, False, False)]


def test_the_current_object_is_not_an_old_version(b):
    versioning(b, "enabled")
    put(b, "k", b"1")
    put(b, "k", b"22")
    older(b, "ObjectMeta", 100)
    older(b, "ObjectVersion", 100)
    rules(b, {"old_version_days": 10})
    run(b)
    assert shown(b) == [("k", 2, True, False)]


def test_uploads_nobody_finished(b):
    rules(b, {"prefix": "a/", "abort_upload_days": 1})
    ups = {k: start(b, k) for k in ("a/old", "a/new", "b", "ancient")}
    for up in ups.values():
        part(b, up, 1, b"1")
    older(b, "Upload", 2, key="a/old")
    older(b, "Upload", 2, key="b")
    older(b, "Upload", 8, key="ancient")   # 7 days without any rule
    run(b)
    sweep(b)
    assert sorted(u["key"] for u in b.client.get(UP).json()["uploads"]) == ["a/new", "b"]
    assert len(files(b)) == 2 and bucket(b)["other_bytes"] == 2


def test_a_bucket_is_looked_at_once_an_hour(b):
    rules(b, {"expire_days": 1})
    run(b)
    put(b, "k")
    older(b, "ObjectMeta", 2)
    run(b)
    assert keys(b) == ["k"]
    with b.SessionLocal() as db:
        db.query(b.Bucket).update({"lifecycle_at": b.models.now() - timedelta(minutes=61)})
        db.commit()
    run(b)
    assert keys(b) == []


def test_one_bucket_that_fails_does_not_stop_the_others(b, monkeypatch):
    rules(b, {"expire_days": 1})
    b.client.post("/buckets", json={"name": "zzz"})
    b.client.put("/buckets/zzz/lifecycle", json={"rules": [{"expire_days": 1}]})
    for name in ("photos", "zzz"):
        b.client.put(f"/buckets/{name}/objects/k", content=b"x")
    older(b, "ObjectMeta", 2)
    real, seen = b.sweeper.remove_object, []

    def once(db, bucket_, obj):
        seen.append(bucket_.name)
        if len(seen) == 1:
            raise RuntimeError("no")
        real(db, bucket_, obj)
    monkeypatch.setattr(b.sweeper, "remove_object", once)
    run(b)
    assert sorted(seen) == ["photos", "zzz"]
    with b.SessionLocal() as db:
        assert db.query(b.ObjectMeta).count() == 1
