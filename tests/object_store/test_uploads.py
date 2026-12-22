"""Large objects in parts: each part is stored by itself and `complete` only writes down their order."""
import hashlib
from datetime import timedelta

import pytest

from tests.object_store.test_isolation import as_project, create, store, sweep  # noqa: F401
from tests.object_store.test_objects import URL, bucket, files, put

UP = "/buckets/photos/uploads"


@pytest.fixture
def b(store):  # noqa: F811
    create(store)
    return store


def start(s, key="big", **more):
    r = s.client.post(UP, json={"key": key, **more})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def part(s, up, n, body):
    return s.client.put(f"{UP}/{up}/parts/{n}", content=body)


def complete(s, up, **more):
    return s.client.post(f"{UP}/{up}/complete", **more)


@pytest.fixture
def big(b):
    up = start(b, content_type="a/b", metadata={"n": "one"})
    for n, body in ((3, b"cc"), (1, b"aaaa"), (2, b"bbb")):   # in any order
        assert part(b, up, n, body).status_code == 200
    assert complete(b, up).status_code == 200
    return b


def test_parts_become_one_object(b):
    up = start(b, content_type="a/b", metadata={"n": "one"})
    etags = [part(b, up, n, body).json()["etag"] for n, body in ((1, b"aaaa"), (2, b"bbb"))]
    assert etags[0] == hashlib.md5(b"aaaa").hexdigest()
    assert b.client.get(f"{URL}/big").status_code == 404 and (bucket(b)["object_count"], bucket(b)["other_bytes"]) == (0, 7)
    before = files(b)

    r = complete(b, up)

    assert r.status_code == 200, r.text
    want = hashlib.md5(b"".join(bytes.fromhex(e) for e in etags)).hexdigest() + "-2"
    assert (r.json()["size"], r.json()["etag"], r.json()["content_type"], r.json()["metadata"]) == (7, want, "a/b", {"n": "one"})
    assert b.client.get(f"{URL}/big").content == b"aaaabbb" and files(b) == before
    assert (bucket(b)["size_bytes"], bucket(b)["other_bytes"], bucket(b)["object_count"]) == (7, 0, 1)
    assert b.client.get(UP).json()["uploads"] == []


@pytest.mark.parametrize("value, body", [("bytes=0-0", b"a"), ("bytes=3-4", b"ab"), ("bytes=4-6", b"bbb"), ("bytes=2-8", b"aabbbcc"), ("bytes=-3", b"bcc"), ("bytes=7-", b"cc")])
def test_a_range_goes_over_the_parts(big, value, body):
    r = big.client.get(f"{URL}/big", headers={"Range": value})
    assert (r.status_code, r.content, r.headers["content-length"]) == (206, body, str(len(body)))


def test_a_part_sent_again_takes_the_place_of_the_first(b):
    up = start(b)
    part(b, up, 1, b"wrong")
    part(b, up, 1, b"ok")
    assert [(p["number"], p["size"]) for p in b.client.get(f"{UP}/{up}").json()["parts"]] == [(1, 2)]
    complete(b, up)
    sweep(b)
    assert b.client.get(f"{URL}/big").content == b"ok" and len(files(b)) == 1 and bucket(b)["other_bytes"] == 0


def test_complete_takes_the_named_parts_and_drops_the_rest(b):
    up = start(b)
    etags = [part(b, up, n, body).json()["etag"] for n, body in ((1, b"a"), (2, b"b"), (3, b"c"))]
    assert complete(b, up, json={"parts": [{"number": 1, "etag": etags[1]}]}).status_code == 400
    assert complete(b, up, json={"parts": [{"number": 9}]}).status_code == 400
    assert complete(b, up, json={"parts": [{"number": 1}, {"number": 1}]}).status_code == 400

    assert complete(b, up, json={"parts": [{"number": 1, "etag": f'"{etags[0]}"'}, {"number": 3}]}).status_code == 200
    sweep(b)
    assert b.client.get(f"{URL}/big").content == b"ac" and len(files(b)) == 2 and bucket(b)["other_bytes"] == 0


def test_an_upload_without_parts_is_not_completed(b):
    assert complete(b, start(b)).status_code == 400


def test_complete_can_be_asked_twice(b):   # the answer to the first may be lost
    up = start(b)
    part(b, up, 1, b"a")
    first = complete(b, up).json()
    assert complete(b, up).json() == first and first["version_id"] == up
    put(b, "big", b"new")
    assert complete(b, up).status_code == 404


def test_complete_with_if_none_match_does_not_replace(b):
    up = start(b)
    part(b, up, 1, b"a")
    put(b, "big", b"there")
    assert complete(b, up, headers={"If-None-Match": "*"}).status_code == 412
    assert b.client.get(f"{URL}/big").content == b"there"
    assert complete(b, up).status_code == 200


def test_an_aborted_upload_leaves_nothing(b):
    up = start(b)
    part(b, up, 1, b"a")
    assert b.client.delete(f"{UP}/{up}").status_code == 204
    sweep(b)
    assert files(b) == [] and bucket(b)["other_bytes"] == 0
    assert part(b, up, 2, b"a").status_code == 404 and b.client.delete(f"{UP}/{up}").status_code == 404


def test_an_upload_aborted_while_a_part_comes_in(b, monkeypatch):
    up = start(b)
    driver = b.drivers.FilesystemDriver
    real = driver.put_object

    def slow(self, bucket_name, key, body):
        real(self, bucket_name, key, body)
        assert b.client.delete(f"{UP}/{up}").status_code == 204
    monkeypatch.setattr(driver, "put_object", slow)
    assert part(b, up, 1, b"a").status_code == 404
    sweep(b)
    assert files(b) == [] and bucket(b)["other_bytes"] == 0


@pytest.mark.parametrize("n", ["0", "1001", "x"])
def test_a_part_has_a_number_from_1_to_1000(b, n):
    assert part(b, start(b), n, b"a").status_code == 422


@pytest.mark.parametrize("body", [{"key": ""}, {"key": "x" * 1025}, {"key": "k", "metadata": {"a b": "1"}}, {"key": "k", "content_type": "a\nb"}, {"key": "k", "expires_at": "2001-01-01T00:00:00Z"}])
def test_what_an_object_cannot_have_is_refused_at_the_start(b, body):
    assert b.client.post(UP, json=body).status_code in (400, 422)


def test_a_part_that_is_too_large(b, monkeypatch):
    up = start(b)
    monkeypatch.setattr(b.storage, "MAX_OBJECT", 3)
    assert part(b, up, 1, b"xxxx").status_code == 413
    part(b, up, 1, b"xx")
    part(b, up, 2, b"xx")
    assert complete(b, up).json()["size"] == 4   # the limit is for one body
    r = b.client.put(f"{URL}/copy", headers={"X-Copy-From": "photos/big"})
    assert r.status_code == 413


def test_uploads_belong_to_the_project(b):
    up = start(b)
    as_project(b, "z")
    b.client.post("/buckets", json={"name": "mine"})
    assert part(b, up, 1, b"a").status_code == 404
    assert b.client.put(f"/buckets/mine/uploads/{up}/parts/1", content=b"a").status_code == 404
    assert b.client.get(f"/buckets/mine/uploads/{up}").status_code == 404 and b.client.get(UP).status_code == 404


def test_the_list_of_uploads(b):
    ups = sorted(start(b, key) for key in ("a", "b", "c"))
    part(b, ups[0], 1, b"12")
    r = b.client.get(UP, params={"limit": 2}).json()
    assert [(u["id"], u["part_count"], u["size"]) for u in r["uploads"]] == [(ups[0], 1, 2), (ups[1], 0, 0)] and r["next_marker"] == ups[1]
    r = b.client.get(UP, params={"limit": 2, "marker": ups[1]}).json()
    assert [u["id"] for u in r["uploads"]] == ups[2:] and r["next_marker"] is None


def test_an_object_in_parts_is_copied_replaced_and_deleted_whole(big):
    assert big.client.put(f"{URL}/copy", headers={"X-Copy-From": "photos/big"}).json()["etag"] == hashlib.md5(b"aaaabbbcc").hexdigest()
    put(big, "big", b"small")
    big.client.delete(f"{URL}/copy")
    sweep(big)
    assert big.client.get(f"{URL}/big").content == b"small" and len(files(big)) == 1
    assert (bucket(big)["size_bytes"], bucket(big)["other_bytes"]) == (5, 0)


def test_the_parts_of_a_replaced_object_stay_for_its_readers_for_an_hour(big):
    put(big, "big", b"small")
    with big.SessionLocal() as db:
        assert min(g.not_before for g in db.query(big.Garbage)) > big.models.now() + timedelta(minutes=59)


def test_an_object_in_parts_becomes_an_old_version_and_comes_back(big):
    big.client.patch("/buckets/photos", json={"versioning": "enabled"})
    big.client.put(f"{URL}/big", content=b"new")
    old = [v for v in big.client.get("/buckets/photos/versions").json()["versions"] if not v["is_latest"]][0]["version_id"]
    sweep(big)
    assert big.client.get(f"{URL}/big", params={"version_id": old}).content == b"aaaabbbcc"
    assert big.client.post(f"/buckets/photos/versions/{old}/restore").status_code == 200
    assert big.client.get(f"{URL}/big").content == b"aaaabbbcc"


def test_a_bucket_goes_with_its_parts_and_uploads(big):
    up = start(big, "other")
    part(big, up, 1, b"zz")
    big.client.delete(f"{URL}/big")
    assert big.client.delete("/buckets/photos").status_code == 409   # the unfinished upload
    assert big.client.delete("/buckets/photos?force=true").status_code == 200
    sweep(big)
    assert list(big.root.iterdir()) == []


def test_a_part_that_is_missing_in_the_backend_is_a_404_before_the_answer_starts(big):
    for f in files(big):
        f.unlink()
    assert big.client.get(f"{URL}/big").status_code == 404
