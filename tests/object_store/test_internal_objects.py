"""Other services of CloudX read, write and delete objects in a bucket of a project: database-api the logs of a database."""
import pytest

from tests.object_store.test_isolation import anonymous, store  # noqa: F401
from tests.object_store.test_signed import b, path  # noqa: F401

TOKEN = {"X-Internal-Token": "it"}


@pytest.fixture
def i(b, monkeypatch):  # noqa: F811
    monkeypatch.setenv("INTERNAL_TOKEN", "it")
    b.bid = b.client.get("/buckets/photos").json()["id"]
    anonymous(b)
    return b


def sign(i, bid=None, headers=TOKEN, **body):
    return i.client.post(f"/internal/buckets/{bid or i.bid}/signed-urls", json=body, headers=headers)


def test_many_urls_at_once_that_write_and_read(i):
    r = sign(i, keys=["log/1/a.gz", "log/1/b.gz"], method="PUT", expires_in=60)
    assert r.status_code == 200 and set(r.json()["urls"]) == {"log/1/a.gz", "log/1/b.gz"}
    for url in r.json()["urls"].values():
        assert i.client.put(path({"url": url}), content=b"x").status_code == 200
    read = sign(i, keys=["log/1/a.gz"]).json()["urls"]["log/1/a.gz"]
    assert i.client.get(path({"url": read})).content == b"x"


def test_objects_are_deleted_and_those_that_are_gone_are_no_error(i):
    url = path({"url": sign(i, keys=["k"]).json()["urls"]["k"]})
    r = i.client.post(f"/internal/buckets/{i.bid}/delete-objects", json={"keys": ["k", "never"]}, headers=TOKEN)
    assert r.status_code == 204 and i.client.get(url).status_code == 404


def test_only_with_the_internal_token_and_only_for_a_bucket_that_is_there(i):
    assert sign(i, keys=["k"], headers={}).status_code in (401, 403)
    assert i.client.post(f"/internal/buckets/{i.bid}/delete-objects", json={"keys": ["k"]}).status_code in (401, 403)
    assert sign(i, bid="nope", keys=["k"]).status_code == 404
    assert sign(i, keys=[]).status_code == 422 and sign(i, keys=["k"] * 1001).status_code == 422 and sign(i, keys=[""]).status_code == 400


def test_an_empty_bucket_is_deleted_and_no_other(i):
    url = f"/internal/buckets/{i.bid}"
    assert i.client.delete(url).status_code in (401, 403)
    assert i.client.delete(url, headers=TOKEN).status_code == 409
    i.client.post(f"{url}/delete-objects", json={"keys": ["k"]}, headers=TOKEN)
    assert i.client.delete(url, headers=TOKEN).status_code == 204 and i.client.delete(url, headers=TOKEN).status_code == 404
