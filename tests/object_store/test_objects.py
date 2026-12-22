"""Objects: raw uploads that are streamed, replaced as a whole, read in parts, listed in pages, copied, described and expired."""
import hashlib
import time
from datetime import datetime, timedelta

import pytest

from tests.object_store.test_isolation import anonymous, as_project, create, store, sweep  # noqa: F401

URL = "/buckets/photos/objects"


@pytest.fixture
def b(store):  # noqa: F811
    create(store)
    return store


def put(s, key, body=b"x", **headers):
    return s.client.put(f"{URL}/{key}", content=body, headers={k.replace("_", "-"): v for k, v in headers.items()})


def bucket(s, name="photos"):
    return s.client.get(f"/buckets/{name}").json()


def files(s):
    return sorted(p for p in s.root.rglob("*") if p.is_file())


# ── writing ──────────────────────────────────────────────────────────────────

def test_a_raw_body_is_the_object(b):
    r = put(b, "a/b c.txt", b"hello", Content_Type="text/plain", X_Object_Meta_Colour="red")

    assert r.status_code == 200, r.text
    assert (r.json()["size"], r.json()["etag"], r.json()["metadata"]) == (5, hashlib.md5(b"hello").hexdigest(), {"colour": "red"})
    g = b.client.get(f"{URL}/a/b c.txt")
    assert g.content == b"hello" and g.headers["content-type"].startswith("text/plain")
    assert g.headers["etag"] == f'"{hashlib.md5(b"hello").hexdigest()}"' and g.headers["x-object-meta-colour"] == "red"
    assert g.headers["content-length"] == "5" and "last-modified" in g.headers


def test_a_body_that_comes_in_pieces_is_put_together(b):
    def pieces():
        for i in range(300):
            yield bytes([i % 256]) * 1000

    assert b.client.put(f"{URL}/k", content=pieces()).json()["size"] == 300_000
    assert b.client.get(f"{URL}/k").content == b"".join(pieces())


def test_the_form_of_older_clients_still_works(b):
    r = b.client.put(f"{URL}/k", files={"file": ("k", b"form", "image/png")})
    assert r.status_code == 200 and r.json()["content_type"] == "image/png"
    assert b.client.get(f"{URL}/k").content == b"form"


def test_an_object_that_is_too_large_is_refused_and_leaves_nothing(b, monkeypatch):
    monkeypatch.setattr(b.storage, "MAX_OBJECT", 10)

    assert put(b, "k", b"x" * 11).status_code == 413
    assert b.client.put(f"{URL}/k", content=(b"xxxx" for _ in range(4))).status_code == 413   # no Content-Length

    sweep(b)
    assert files(b) == [] and bucket(b)["object_count"] == 0


def test_replacing_an_object_counts_only_the_new_one_and_drops_the_old_content(b):
    put(b, "k", b"12345")
    put(b, "k", b"123")

    assert (bucket(b)["size_bytes"], bucket(b)["object_count"]) == (3, 1)
    assert len(files(b)) == 2   # a reader that has just found the old one can still read it
    sweep(b)
    assert len(files(b)) == 1 and b.client.get(f"{URL}/k").content == b"123"


def test_a_failed_upload_leaves_the_object_as_it_was(b, monkeypatch):
    put(b, "k", b"old")
    driver = b.drivers.FilesystemDriver

    def half(self, bucket_name, key, body):
        body.read(1)
        raise OSError("disk full: /secret/path")
    monkeypatch.setattr(driver, "put_object", half)

    r = put(b, "k", b"new")

    assert r.status_code == 502 and "secret" not in r.text
    assert b.client.get(f"{URL}/k").content == b"old" and bucket(b)["size_bytes"] == 3


def test_a_key_may_be_a_prefix_of_another(b):
    assert [put(b, k).status_code for k in ("a", "a/b", "a/b/c", "a/")] == [200] * 4
    assert b.client.get(f"{URL}/a/b").content == b"x"


@pytest.mark.parametrize("key", ["k" * 1025, "a%00b"])
def test_a_key_that_cannot_be_kept_is_refused(b, key):
    assert put(b, key).status_code == 400


def test_if_none_match_does_not_replace(b):
    assert put(b, "k", b"1", If_None_Match="*").status_code == 200
    assert put(b, "k", b"2", If_None_Match="*").status_code == 412
    assert b.client.get(f"{URL}/k").content == b"1"


def test_a_bucket_deleted_during_an_upload_keeps_nothing(b, monkeypatch):
    driver = b.drivers.FilesystemDriver
    real = driver.put_object

    def slow(self, *a):
        real(self, *a)
        assert b.client.delete("/buckets/photos").status_code == 200
    monkeypatch.setattr(driver, "put_object", slow)

    assert put(b, "k").status_code == 404
    sweep(b)
    assert files(b) == []


# ── reading ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value, status, body, content_range", [
    ("bytes=2-4", 206, b"234", "bytes 2-4/10"), ("bytes=7-", 206, b"789", "bytes 7-9/10"), ("bytes=-3", 206, b"789", "bytes 7-9/10"),
    ("bytes=8-99", 206, b"89", "bytes 8-9/10"), ("bytes=10-", 416, None, "bytes */10"), ("bytes=-0", 416, None, "bytes */10"),
    ("bytes=4-2", 200, b"0123456789", None), ("bytes=0-1,4-5", 200, b"0123456789", None), ("lines=1-2", 200, b"0123456789", None),
])
def test_ranges(b, value, status, body, content_range):
    put(b, "k", b"0123456789")
    r = b.client.get(f"{URL}/k", headers={"Range": value})
    assert r.status_code == status and r.headers.get("content-range") == content_range
    if body is not None:
        assert r.content == body and r.headers["content-length"] == str(len(body))


def test_an_empty_object(b):
    put(b, "k", b"")
    r = b.client.get(f"{URL}/k")
    assert (r.status_code, r.content, r.headers["content-length"]) == (200, b"", "0")
    assert b.client.get(f"{URL}/k", headers={"Range": "bytes=0-"}).status_code == 416


def test_conditions(b):
    etag = put(b, "k", b"v").json()["etag"]
    get = lambda **h: b.client.get(f"{URL}/k", headers={k.replace("_", "-"): v for k, v in h.items()}).status_code  # noqa: E731
    assert get(If_None_Match=f'"{etag}"') == 304 and get(If_None_Match=f'W/"{etag}", "x"') == 304 and get(If_None_Match='"x"') == 200
    assert get(If_Match=f'"{etag}"') == 200 and get(If_Match="*") == 200 and get(If_Match='"x"') == 412


def test_head_says_what_get_would(b):
    put(b, "k", b"hello", X_Object_Meta_A="1")
    r = b.client.head(f"{URL}/k")
    assert r.status_code == 200 and r.content == b"" and r.headers["content-length"] == "5" and r.headers["x-object-meta-a"] == "1"
    assert b.client.head(f"{URL}/nothing").status_code == 404


@pytest.mark.parametrize("value", ["text/plain", "text/html; charset=iso-8859-1"])
def test_the_type_is_sent_as_it_was_given(b, value):   # no charset is added to it
    put(b, "k", b"v", Content_Type=value)
    for r in (b.client.get(f"{URL}/k"), b.client.head(f"{URL}/k"), b.client.get(f"{URL}/k", headers={"Range": "bytes=0-0"})):
        assert r.headers.get_list("content-type") == [value]


# ── listing ──────────────────────────────────────────────────────────────────

def listed(s, **params):
    r = s.client.get(URL, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_a_listing_is_in_byte_order_and_in_pages(b):
    keys = ["B", "a", "a b", "a-b", "a/1", "a_b", "b", "é"]
    for k in reversed(keys):
        put(b, k)

    seen, marker = [], ""
    while True:
        page = listed(b, limit=3, marker=marker)
        seen += [o["key"] for o in page["objects"]]
        marker = page["next_marker"]
        if not marker:
            break
    assert seen == keys


def test_a_prefix_is_text_not_a_pattern(b):
    for k in ("a_1", "aX1", "a%1", "A_1", "b"):
        put(b, k)
    assert [o["key"] for o in listed(b, prefix="a_")["objects"]] == ["a_1"]
    assert [o["key"] for o in listed(b, prefix="a%")["objects"]] == ["a%1"]
    assert len(listed(b, prefix="a")["objects"]) == 3


def test_a_delimiter_makes_folders(b):
    for k in ("x", "d/1", "d/2", "d/e/3", "d.txt", "z/1"):
        put(b, k)
    top = listed(b, delimiter="/")
    assert (top["prefixes"], [o["key"] for o in top["objects"]]) == (["d/", "z/"], ["d.txt", "x"])
    inner = listed(b, delimiter="/", prefix="d/")
    assert (inner["prefixes"], [o["key"] for o in inner["objects"]]) == (["d/e/"], ["d/1", "d/2"])


def test_folders_are_paged_too_and_none_comes_twice(b, monkeypatch):
    monkeypatch.setattr(b.listing, "BATCH", 4)
    for d in "abc":
        for i in range(10):
            put(b, f"{d}/{i}")
    put(b, "b.txt")
    seen, marker = [], ""
    while True:
        page = listed(b, delimiter="/", limit=1, marker=marker)
        seen += page["prefixes"] + [o["key"] for o in page["objects"]]
        marker = page["next_marker"]
        if not marker:
            break
    assert seen == ["a/", "b.txt", "b/", "c/"]


@pytest.mark.parametrize("limit", [0, 1001])
def test_a_page_has_1_to_1000_entries(b, limit):
    assert b.client.get(URL, params={"limit": limit}).status_code == 422


# ── copies, metadata, expiry ─────────────────────────────────────────────────

def test_an_object_is_copied_with_what_is_known_of_it(b):
    b.client.post("/buckets", json={"name": "other"})
    put(b, "a b%231", b"data", Content_Type="text/css", X_Object_Meta_A="1")

    r = b.client.put("/buckets/other/objects/copy", headers={"X-Copy-From": "photos/a%20b%231"})

    assert r.status_code == 200, r.text
    assert (r.json()["content_type"], r.json()["metadata"], r.json()["size"]) == ("text/css", {"a": "1"}, 4)
    b.client.delete(f"{URL}/a b%231")
    sweep(b)
    assert b.client.get("/buckets/other/objects/copy").content == b"data"


def test_a_copy_can_be_made_of_what_the_caller_can_read_and_nothing_else(b):
    put(b, "k", b"secret")
    as_project(b, "z")
    b.client.post("/buckets", json={"name": "mine"})
    assert b.client.put("/buckets/mine/objects/k", headers={"X-Copy-From": "photos/k"}).status_code == 404
    as_project(b, "a")
    b.client.patch("/buckets/photos", json={"visibility": "public-read"})
    as_project(b, "z")
    assert b.client.put("/buckets/mine/objects/k", headers={"X-Copy-From": "photos/k"}).status_code == 200


def test_what_is_known_of_an_object_can_be_changed(b):
    put(b, "k", b"v", X_Object_Meta_A="1", Content_Type="text/plain")
    r = b.client.patch(f"{URL}/k", json={"metadata": {"b": "2"}, "content_type": "text/html"})
    assert r.status_code == 200 and r.json()["metadata"] == {"b": "2"} and r.json()["content_type"] == "text/html"
    assert b.client.patch(f"{URL}/none", json={}).status_code == 404


@pytest.mark.parametrize("meta", [{"a b": "1"}, {"a": "x\r\ny: 1"}, {"a": "é"}, {"a": "v" * 257}, {f"k{i}": "v" for i in range(65)}])
def test_metadata_that_cannot_be_a_header_is_refused(b, meta):
    put(b, "k")
    assert b.client.patch(f"{URL}/k", json={"metadata": meta}).status_code == 400


@pytest.mark.parametrize("value", ["text/plain\r\nx: y", "é/é", ""])
def test_a_content_type_that_cannot_be_a_header_is_refused(b, value):
    put(b, "k")
    assert b.client.patch(f"{URL}/k", json={"content_type": value}).status_code in (400, 422)


def test_an_expired_object_is_gone_and_then_removed(b):
    r = put(b, "k", b"12", X_Delete_After="3600")
    assert r.json()["expires_at"] is not None
    put(b, "stays", b"1")
    with b.SessionLocal() as db:
        db.query(b.ObjectMeta).filter_by(key="k").update({"expires_at": datetime.utcnow() - timedelta(seconds=1)})
        db.commit()

    assert b.client.get(f"{URL}/k").status_code == 404 and [o["key"] for o in listed(b)["objects"]] == ["stays"]

    with b.SessionLocal() as db:
        b.sweeper.remove_expired(db)
    sweep(b)
    assert (bucket(b)["object_count"], bucket(b)["size_bytes"], len(files(b))) == (1, 1, 1)


def test_a_put_over_an_expired_object_is_a_new_object(b):
    put(b, "k", b"12", X_Delete_After="3600")
    with b.SessionLocal() as db:
        db.query(b.ObjectMeta).update({"expires_at": datetime.utcnow() - timedelta(seconds=1)})
        db.commit()
    assert put(b, "k", b"1", If_None_Match="*").status_code == 200
    assert b.client.get(f"{URL}/k").content == b"1" and bucket(b)["size_bytes"] == 1


@pytest.mark.parametrize("header, value", [("X-Delete-After", "0"), ("X-Delete-After", "x"), ("X-Delete-At", "1"), ("X-Delete-At", "9" * 30)])
def test_an_expiry_must_be_in_the_future(b, header, value):
    assert b.client.put(f"{URL}/k", content=b"x", headers={header: value}).status_code == 400


def test_an_expiry_as_a_time(b):
    at = int(time.time()) + 1000
    expires = put(b, "k", X_Delete_At=str(at)).json()["expires_at"]
    assert datetime.fromisoformat(expires).timestamp() == at


# ── who may read ─────────────────────────────────────────────────────────────

def test_a_private_bucket_is_read_with_a_login_from_anywhere(b):   # the client's address is not one of the cloud
    put(b, "k", b"v")
    assert b.client.get(f"{URL}/k").content == b"v"


def test_without_a_login_a_private_bucket_looks_like_one_that_is_not_there(b):
    put(b, "k")
    anonymous(b)
    answers = {(r.status_code, r.text) for r in (b.client.get(f"/buckets/{n}/objects{p}") for n in ("photos", "nothing") for p in ("", "/k"))}
    assert len(answers) == 1 and answers.pop()[0] == 401


def test_a_public_bucket_is_found_by_its_id_and_a_private_one_of_another_project_is_not(b):
    put(b, "k", b"v")
    bid = bucket(b)["id"]
    assert b.client.get(f"/buckets/{bid}/objects/k").content == b"v"
    as_project(b, "z")
    assert b.client.get(f"/buckets/{bid}/objects/k").status_code == 404 and b.client.get(f"/buckets/{bid}").status_code == 404
    as_project(b, "a")
    b.client.patch("/buckets/photos", json={"visibility": "public-read"})
    for who in ({"role": "member", "project_id": "z"}, {}):
        b.who.clear()
        b.who.update(who)
        assert b.client.get(f"/buckets/{bid}/objects/k").content == b"v"


def test_a_bucket_named_as_the_id_of_a_public_one_does_not_take_its_place(b):
    b.client.patch("/buckets/photos", json={"visibility": "public-read"})
    put(b, "k", b"real")
    bid = bucket(b)["id"]
    as_project(b, "z")
    b.client.post("/buckets", json={"name": bid, "visibility": "public-read"})
    b.client.put(f"/buckets/{bid}/objects/k", content=b"fake")
    anonymous(b)
    assert b.client.get(f"/buckets/{bid}/objects/k").content == b"real"
