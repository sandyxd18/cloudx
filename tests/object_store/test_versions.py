"""Versioning: what is replaced or deleted stays as an old version until somebody deletes it for good."""
import pytest

from tests.object_store.test_isolation import anonymous, as_project, create, old_bucket, store, sweep  # noqa: F401
from tests.object_store.test_objects import URL, bucket, files, put


@pytest.fixture
def b(store):  # noqa: F811
    create(store)
    assert versioning(store, "enabled").status_code == 200
    return store


def versioning(s, value):
    return s.client.patch("/buckets/photos", json={"versioning": value})


def versions(s, **params):
    r = s.client.get("/buckets/photos/versions", params=params)
    assert r.status_code == 200, r.text
    return r.json()["versions"]


def shown(s, **params):
    return [(v["key"], v["size"], v["is_latest"], v["is_delete_marker"]) for v in versions(s, **params)]


def read(s, key, version=None):
    r = s.client.get(f"{URL}/{key}", params={"version_id": version} if version else {})
    return r.content if r.status_code == 200 else r.status_code


def test_a_bucket_keeps_no_versions_until_it_is_told_to(store):  # noqa: F811
    create(store)
    assert bucket(store)["versioning"] == "off"
    put(store, "k", b"1")
    put(store, "k", b"22")
    assert shown(store) == [("k", 2, True, False)]
    assert versioning(store, "off").status_code == 422   # suspended is the way back


def test_a_change_of_one_setting_leaves_the_other(b):
    b.client.patch("/buckets/photos", json={"visibility": "public-read"})
    assert (bucket(b)["visibility"], bucket(b)["versioning"]) == ("public-read", "enabled")
    assert b.client.patch("/buckets/photos", json={}).status_code == 422


def test_replacing_keeps_the_old_content(b):
    first = put(b, "k", b"1", Content_Type="a/b", X_Object_Meta_N="one").json()["version_id"]
    second = put(b, "k", b"22")
    assert second.json()["version_id"] != first
    sweep(b)

    assert read(b, "k") == b"22" and read(b, "k", first) == b"1"
    old = b.client.get(f"{URL}/k", params={"version_id": first})
    assert (old.headers["content-type"], old.headers["x-object-meta-n"], old.headers["x-object-version-id"]) == ("a/b", "one", first)
    assert b.client.head(f"{URL}/k").headers["x-object-version-id"] == second.json()["version_id"]
    assert shown(b) == [("k", 2, True, False), ("k", 1, False, False)]
    assert (bucket(b)["size_bytes"], bucket(b)["other_bytes"], bucket(b)["object_count"]) == (2, 1, 1)


def test_deleting_leaves_a_marker_and_deleting_that_brings_the_object_back(b):
    put(b, "k", b"1")
    r = b.client.delete(f"{URL}/k").json()

    assert read(b, "k") == 404 and b.client.get(URL).json()["objects"] == []
    assert shown(b) == [("k", 0, True, True), ("k", 1, False, False)]
    assert (bucket(b)["size_bytes"], bucket(b)["other_bytes"], bucket(b)["object_count"]) == (0, 1, 0)
    assert read(b, "k", r["delete_marker"]) == 404

    assert b.client.delete(f"{URL}/k", params={"version_id": r["delete_marker"]}).status_code == 200
    sweep(b)
    assert read(b, "k") == b"1" and shown(b) == [("k", 1, True, False)]
    assert (bucket(b)["size_bytes"], bucket(b)["other_bytes"], bucket(b)["object_count"]) == (1, 0, 1)


def test_deleting_what_is_not_there_leaves_no_marker(b):
    assert b.client.delete(f"{URL}/k").json()["delete_marker"] is None
    put(b, "k", b"1")
    b.client.delete(f"{URL}/k")
    b.client.delete(f"{URL}/k")
    assert len(versions(b)) == 2


def test_deleting_the_current_version_for_good_brings_the_one_before_back(b):
    put(b, "k", b"1")
    second = put(b, "k", b"22").json()["version_id"]
    assert b.client.delete(f"{URL}/k", params={"version_id": second}).status_code == 200
    sweep(b)
    assert read(b, "k") == b"1" and len(files(b)) == 1 and bucket(b)["other_bytes"] == 0


def test_a_marker_that_hides_nothing_goes_too(b):
    first = put(b, "k", b"1").json()["version_id"]
    b.client.delete(f"{URL}/k")
    b.client.delete(f"{URL}/k", params={"version_id": first})
    sweep(b)
    assert versions(b) == [] and files(b) == [] and bucket(b)["other_bytes"] == 0


def test_a_version_that_is_not_there_or_of_another_key(b):
    v = put(b, "k", b"1").json()["version_id"]
    put(b, "l", b"1")
    assert read(b, "l", v) == 404 and read(b, "k", "no") == 404
    assert b.client.delete(f"{URL}/l", params={"version_id": v}).status_code == 404
    assert b.client.post("/buckets/photos/versions/no/restore").status_code == 404


def test_an_old_version_is_restored_without_copying(b):
    first = put(b, "k", b"1", X_Object_Meta_N="one").json()["version_id"]
    put(b, "k", b"22")
    before = files(b)

    r = b.client.post(f"/buckets/photos/versions/{first}/restore")

    assert r.status_code == 200 and (r.json()["version_id"], r.json()["metadata"]) == (first, {"n": "one"})
    assert read(b, "k") == b"1" and files(b) == before
    assert shown(b) == [("k", 1, True, False), ("k", 2, False, False)]
    assert (bucket(b)["size_bytes"], bucket(b)["other_bytes"], bucket(b)["object_count"]) == (1, 2, 1)
    assert b.client.post(f"/buckets/photos/versions/{first}/restore").status_code == 200   # it is the current one: nothing to do


def test_a_deleted_object_is_restored_and_a_marker_is_not(b):
    first = put(b, "k", b"1").json()["version_id"]
    marker = b.client.delete(f"{URL}/k").json()["delete_marker"]
    assert b.client.post(f"/buckets/photos/versions/{marker}/restore").status_code == 400
    assert b.client.post(f"/buckets/photos/versions/{first}/restore").status_code == 200
    assert read(b, "k") == b"1"


def test_an_old_version_can_be_copied(b):
    first = put(b, "k", b"1").json()["version_id"]
    put(b, "k", b"22")
    assert b.client.put(f"{URL}/c", headers={"X-Copy-From": f"photos/k?version_id={first}"}).status_code == 200
    assert read(b, "c") == b"1"


def test_suspended_keeps_what_was_kept_and_adds_nothing(b):
    first = put(b, "k", b"1").json()["version_id"]
    versioning(b, "suspended")
    put(b, "k", b"22")     # "1" was stored under versioning: it stays
    put(b, "k", b"333")    # "22" was not
    sweep(b)
    assert shown(b) == [("k", 3, True, False), ("k", 1, False, False)] and len(files(b)) == 2

    b.client.delete(f"{URL}/k")
    assert read(b, "k") == 404 and read(b, "k", first) == b"1"
    assert shown(b) == [("k", 0, True, True), ("k", 1, False, False)]
    put(b, "new", b"1")
    b.client.delete(f"{URL}/new")
    assert versions(b, key="new") == []


def test_old_versions_are_never_public(b):
    first = put(b, "k", b"1").json()["version_id"]
    put(b, "k", b"22")
    b.client.patch("/buckets/photos", json={"visibility": "public-read"})
    for who in (anonymous, lambda s: as_project(s, "z")):
        who(b)
        assert read(b, "k") == b"22"
        assert read(b, "k", first) in (401, 404)
        assert b.client.get("/buckets/photos/versions").status_code in (401, 404)
        assert b.client.put(f"{URL}/c", headers={"X-Copy-From": f"photos/k?version_id={first}"}).status_code in (401, 404)


def test_the_list_of_versions_is_paged_and_filtered(b):
    for key in ("a", "a/b", "b"):
        for body in (b"1", b"22", b"333"):
            put(b, key, body)
    everything = shown(b)
    assert everything == [(k, n, n == 3, False) for k in ("a", "a/b", "b") for n in (3, 2, 1)]
    got, marker = [], None
    while True:
        r = b.client.get("/buckets/photos/versions", params={"limit": 2, **({"marker": marker} if marker else {})}).json()
        got += [(v["key"], v["size"], v["is_latest"], v["is_delete_marker"]) for v in r["versions"]]
        marker = r["next_marker"]
        if not marker:
            break
    assert got == everything
    assert shown(b, prefix="a/") == everything[3:6] and shown(b, key="a") == everything[:3]
    assert b.client.get("/buckets/photos/versions", params={"marker": "x"}).status_code == 400


def test_a_bucket_with_only_old_versions_is_not_empty(b):
    put(b, "k", b"1")
    b.client.delete(f"{URL}/k")
    assert b.client.delete("/buckets/photos").status_code == 409
    assert b.client.delete("/buckets/photos?force=true").status_code == 200
    sweep(b)
    assert list(b.root.iterdir()) == []


def test_an_expired_object_becomes_an_old_version(b):
    first = put(b, "k", b"1", X_Delete_After="3600").json()["version_id"]
    with b.SessionLocal() as db:
        db.query(b.ObjectMeta).update({"expires_at": b.models.now()})
        db.commit()
        b.sweeper.remove_expired(db)
    assert read(b, "k") == 404 and read(b, "k", first) == b"1"
    assert b.client.post(f"/buckets/photos/versions/{first}/restore").json()["expires_at"] is None


def test_a_bucket_that_shares_its_backend_with_another_keeps_no_versions(store):  # noqa: F811
    old_bucket(store, "a", "k")
    old_bucket(store, "b")
    assert versioning(store, "enabled").status_code == 409


def test_content_of_a_bucket_made_before_1_0_26_becomes_a_version(store):  # noqa: F811
    old_bucket(store, "a", "k")
    versioning(store, "enabled")
    old = versions(store)[0]["version_id"]
    put(store, "k", b"22")
    sweep(store)
    assert read(store, "k", old) == b"a" and read(store, "k") == b"22"
    store.client.delete(f"{URL}/k", params={"version_id": old})
    sweep(store)
    assert len(files(store)) == 1


def test_versions_have_policy_actions_of_their_own(b, pfile):
    first = put(b, "k", b"1").json()["version_id"]
    put(b, "k", b"22")
    pfile.write("".join(f'"object-store:version:{a}": "!"\n' for a in ("list", "get", "restore", "delete")))
    assert b.client.get("/buckets/photos/versions").status_code == 403
    assert read(b, "k", first) == 403 and read(b, "k") == b"22"
    assert b.client.post(f"/buckets/photos/versions/{first}/restore").status_code == 403
    assert b.client.delete(f"{URL}/k", params={"version_id": first}).status_code == 403
    assert b.client.delete(f"{URL}/k").status_code == 200   # it only leaves a marker


def test_who_may_not_read_objects_does_not_read_them_as_versions(b, pfile):
    v = put(b, "k", b"1").json()["version_id"]
    pfile.write('"object-store:object:get": "!"\n')
    assert read(b, "k", v) == 403
    assert b.client.put(f"{URL}/c", headers={"X-Copy-From": f"photos/k?version_id={v}"}).status_code == 403
