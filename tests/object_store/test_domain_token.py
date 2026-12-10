"""A domain-scoped token (no project) sees the buckets of its domain's projects, never those of project "default"."""
import time

import pytest
from shared import domain

from tests.object_store.test_isolation import as_project, store  # noqa: F401


@pytest.fixture
def dom(store, monkeypatch):  # noqa: F811
    monkeypatch.setitem(domain._cache, "d1", (time.monotonic() + 600, ["a", "b"]))
    for project in ("a", "b", "c", "default"):
        as_project(store, project)
        assert store.client.post("/buckets", json={"name": f"own-{project}"}).status_code == 201
    as_project(store, "a")
    assert store.client.post("/buckets", json={"name": "same"}).status_code == 201
    as_project(store, "b")
    assert store.client.post("/buckets", json={"name": "same"}).status_code == 201
    store.who.clear()
    store.who.update(role="member", project_id="", scope_type="domain", domain_id="d1", domain_admin=True)
    return store


def names(store):
    return sorted(b["name"] for b in store.client.get("/buckets").json()["buckets"])


def test_lists_the_buckets_of_the_domain_only(dom):
    assert names(dom) == ["own-a", "own-b", "same", "same"]


def test_finds_a_bucket_by_its_name_in_the_domain(dom):
    r = dom.client.get("/buckets/own-b")
    assert r.status_code == 200 and r.json()["project_id"] == "b"
    assert dom.client.put("/buckets/own-a/objects/k", files={"file": ("k", b"x")}).status_code == 200
    assert dom.client.get("/buckets/own-a/objects/k").content == b"x"
    assert dom.client.delete("/buckets/own-b").status_code == 200


@pytest.mark.parametrize("name", ["own-c", "own-default"])
def test_other_projects_buckets_are_not_found(dom, name):
    assert dom.client.get(f"/buckets/{name}").status_code == 404
    assert dom.client.patch(f"/buckets/{name}", json={"visibility": "public-read"}).status_code == 404
    assert dom.client.put(f"/buckets/{name}/objects/k", files={"file": ("k", b"x")}).status_code == 404
    assert dom.client.delete(f"/buckets/{name}/objects/k").status_code == 404
    assert dom.client.delete(f"/buckets/{name}").status_code == 404


def test_a_name_used_by_two_projects_of_the_domain_is_409(dom):
    r = dom.client.get("/buckets/same")
    assert r.status_code == 409 and "project-scoped token" in r.json()["detail"]


def test_an_empty_domain_sees_nothing(dom, monkeypatch):
    monkeypatch.setitem(domain._cache, "d1", (time.monotonic() + 600, []))
    assert names(dom) == []
    assert dom.client.get("/buckets/own-default").status_code == 404
