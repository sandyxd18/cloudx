"""URLs that carry the right to read or write one object, for those without a login."""
import time
from urllib.parse import parse_qs, quote, urlsplit

import pytest

from tests.object_store.test_isolation import anonymous, as_project, create, store, sweep  # noqa: F401

GATEWAY = "https://cloud.example"


@pytest.fixture
def b(store, monkeypatch):  # noqa: F811
    monkeypatch.setenv("GATEWAY_BASE_URL", GATEWAY + "/")
    create(store)
    assert store.client.put("/buckets/photos/objects/k", content=b"hello", headers={"Content-Type": "text/plain"}).status_code == 200
    return store


def sign(s, key="k", **body):
    r = s.client.post("/buckets/photos/signed-urls", json={"key": key, **body})
    assert r.status_code == 201, r.text
    return r.json()


def path(signed):
    url = signed["url"]
    prefix = GATEWAY + "/api/object-store"
    assert url.startswith(prefix + "/signed/")
    return url[len(prefix):]


def test_a_signed_url_reads_the_object_without_a_login(b):
    signed = sign(b, expires_in=600)
    anonymous(b)

    r = b.client.get(path(signed), headers={"Range": "bytes=1-2"})
    assert (r.status_code, r.content, r.headers["content-type"]) == (206, b"el", "text/plain")
    assert r.headers["content-security-policy"] == "sandbox"
    assert b.client.head(path(signed)).headers["content-length"] == "5"
    assert signed["method"] == "GET" and signed["expires_at"].endswith("+00:00")
    assert abs(int(parse_qs(urlsplit(signed["url"]).query)["expires"][0]) - time.time() - 600) < 5


def test_a_key_with_characters_of_a_url_is_signed_and_found(b):
    key = "dir x/ä?&#+.txt"   # no "%": the test client unquotes twice
    assert b.client.put(f"/buckets/photos/objects/{quote(key)}", content=b"odd").status_code == 200
    signed = sign(b, key)
    anonymous(b)
    assert b.client.get(path(signed)).content == b"odd"


@pytest.mark.parametrize("change", [lambda u: u.replace("/k?", "/other?"), lambda u: u.replace("expires=", "expires=1"), lambda u: u[:-1] + ("0" if u[-1] != "0" else "1"),
                                    lambda u: u.split("&signature")[0], lambda u: u.split("?")[0], lambda u: u.replace("signature=", "signature=%C3%A4"),
                                    lambda u: u.replace("expires=", "expires=x")])
def test_a_url_that_was_changed_opens_nothing(b, change):
    b.client.put("/buckets/photos/objects/other", content=b"secret")
    url = change(path(sign(b)))
    anonymous(b)
    r = b.client.get(url)
    assert r.status_code == 403 and b"secret" not in r.content


def test_a_url_for_one_bucket_does_not_open_another_and_a_missing_bucket_answers_the_same(b):
    url = path(sign(b))
    bid = url.split("/")[2]
    as_project(b, "b")
    create(b)
    other = b.client.get("/buckets/photos").json()["id"]
    b.client.put("/buckets/photos/objects/k", content=b"of b")
    anonymous(b)
    wrong, missing = b.client.get(url.replace(bid, other)), b.client.get(url.replace(bid, "nothing"))
    assert wrong.status_code == missing.status_code == 403 and wrong.json() == missing.json()


def test_a_url_ends_at_its_time(b, monkeypatch):
    url = path(sign(b, expires_in=60))
    anonymous(b)
    assert b.client.get(url).status_code == 200
    later = time.time() + 61
    monkeypatch.setattr(b.signing.time, "time", lambda: later)
    assert b.client.get(url).status_code == 403


@pytest.mark.parametrize("body", [{"expires_in": 0}, {"expires_in": 604801}, {"method": "DELETE"}])
def test_what_cannot_be_signed(b, body):
    assert b.client.post("/buckets/photos/signed-urls", json={"key": "k", **body}).status_code == 422


def test_a_url_for_an_upload_writes_that_object_and_nothing_else(b):
    put, get = path(sign(b, "in", method="PUT")), path(sign(b, "in"))
    anonymous(b)
    assert b.client.put(get, content=b"x").status_code == 403, "a URL for reading does not write"
    assert b.client.get(put).status_code == 403, "nor the other way round"
    r = b.client.put(put, content=b"sent", headers={"Content-Type": "image/png", "X-Object-Meta-By": "guest"})
    assert r.status_code == 200, r.text
    assert b.client.put(put, headers={"X-Copy-From": "photos/k"}).status_code == 400
    r = b.client.get(get)
    assert (r.content, r.headers["content-type"], r.headers["x-object-meta-by"]) == (b"sent", "image/png", "guest")


def test_all_urls_of_a_bucket_are_cancelled_at_once(b):
    old = path(sign(b))
    assert b.client.delete("/buckets/photos/signed-urls").status_code == 204
    new = path(sign(b))
    anonymous(b)
    assert b.client.get(old).status_code == 403
    assert b.client.get(new).status_code == 200


def test_only_the_project_of_the_bucket_signs(b):
    bid = b.client.get("/buckets/photos").json()["id"]
    b.client.put("/buckets/photos/acl", json={"read": {"projects": ["b"]}, "write": {"projects": ["b"]}})
    as_project(b, "b")
    assert b.client.post(f"/buckets/{bid}/signed-urls", json={"key": "k"}).status_code == 404
    assert b.client.delete(f"/buckets/{bid}/signed-urls").status_code == 404


def test_the_signing_key_is_never_shown(b):
    sign(b)
    with b.SessionLocal() as db:
        key = db.query(b.models.Bucket).one().signing_key
    assert len(key) >= 32
    assert key not in b.client.get("/buckets/photos").text + b.client.get("/buckets").text


def test_who_may_not_read_or_write_objects_does_not_sign_either(b, pfile):
    pfile.write('"object-store:object:get": "role:admin"\n')
    assert b.client.post("/buckets/photos/signed-urls", json={"key": "k"}).status_code == 403
    assert b.client.post("/buckets/photos/signed-urls", json={"key": "k", "method": "PUT"}).status_code == 201


def test_urls_that_are_cancelled_while_the_first_one_is_made_do_not_break_it(b):
    from sqlalchemy import event, text

    @event.listens_for(b.SessionLocal, "after_commit", once=True)
    def cancelled(session):
        with b.db.engine.begin() as c:
            c.execute(text("UPDATE object_store_buckets SET signing_key = NULL"))
    signed = sign(b)
    anonymous(b)
    assert b.client.get(path(signed)).status_code == 403
