"""Attach, detach and extend asked by a service that says for which project (k8s-engine): what a member of it may do, and no more."""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from shared.internal import on_behalf_headers
from tests.stack import fresh_service


def member(project):
    return on_behalf_headers({"sub": "k8s-cluster:c1", "username": "k8s-engine", "role": "member", "roles": ["member"], "project_id": project, "scope_type": "project"})


@pytest.fixture
def block(monkeypatch, tmp_path):
    monkeypatch.setenv("INTERNAL_TOKEN", "t" * 32)
    monkeypatch.setenv("COMPUTE_API_URL", "http://compute.test")
    svc = fresh_service("block_store", monkeypatch, tmp_path)
    casts, posts = [], []
    monkeypatch.setattr(svc.clients, "_rpc", SimpleNamespace(cast=lambda *a: casts.append(a), call=lambda *a, **k: {}))
    from services.block_store.app.routers import volumes
    monkeypatch.setattr(volumes.requests, "post", lambda url, **kw: posts.append(url) or SimpleNamespace(status_code=200, json=lambda: {}, text=""))
    monkeypatch.setattr(volumes, "server_locked", lambda server_id: False)
    with svc.SessionLocal() as db:
        db.execute(text("CREATE TABLE IF NOT EXISTS compute_servers (id TEXT, name TEXT, status TEXT, project_id TEXT)"))
        for p in ("p1", "p2"):
            db.execute(text("INSERT INTO compute_servers (id, name, status, project_id) VALUES (:i, :i, 'ACTIVE', :p)"), {"i": f"srv-{p}", "p": p})
            db.add(svc.Volume(id=f"vol-{p}", name=f"v-{p}", size_gb=1, status="available", project_id=p, path="/dev/vg/x"))
        db.commit()
    return SimpleNamespace(c=TestClient(svc.app), posts=posts, casts=casts)


def test_a_member_attaches_detaches_and_extends_its_own_volume(block):
    ask = lambda what, **body: block.c.post(f"/volumes/vol-p1/{what}", json=body, headers=member("p1"))   # noqa: E731
    r = ask("attach", server="srv-p1")
    assert r.status_code == 200, r.text
    assert r.json()["attached_to_server_id"] == "srv-p1"
    assert ask("detach").json()["status"] == "available"
    assert ask("extend", new_size=2).json()["size_gb"] == 2
    assert [u.rsplit("/", 1)[1] for u in block.posts] == ["attach", "detach"]


@pytest.mark.parametrize("volume, server", [("vol-p2", "srv-p1"), ("vol-p1", "srv-p2"), ("vol-p2", "srv-p2")])
def test_what_belongs_to_another_project_is_not_there(block, volume, server):
    r = block.c.post(f"/volumes/{volume}/attach", json={"server": server}, headers=member("p1"))
    assert r.status_code == 404 and block.posts == []


def test_the_volume_of_another_project_is_not_detached_or_extended(block):
    assert block.c.post("/volumes/vol-p2/attach", json={"server": "srv-p2"}, headers=member("p2")).status_code == 200
    block.posts.clear()
    assert [block.c.post(f"/volumes/vol-p2/{w}", json={"new_size": 9}, headers=member("p1")).status_code for w in ("detach", "extend")] == [404, 404]
    assert block.posts == [] and block.casts == []


def test_without_the_internal_token_the_claims_say_nothing(block):
    claims = {k: v for k, v in member("p1").items() if k != "X-Internal-Token"}
    for headers in (claims, {**claims, "X-Internal-Token": "wrong"}):
        assert block.c.post("/volumes/vol-p1/attach", json={"server": "srv-p1"}, headers=headers).status_code == 401
