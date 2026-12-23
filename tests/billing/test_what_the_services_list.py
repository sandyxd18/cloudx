"""The lists that billing-worker reads, from the services themselves: complete, for services only, and what they mean for billing."""
import pytest

from services.billing_worker.app import main as w
from tests.block_store.test_orphan_snapshot import env  # noqa: F401
from tests.container import test_container_api as containers
from tests.container.test_container_api import ct  # noqa: F401
from tests.file_store import test_file_store_api as shares
from tests.file_store.test_file_store_api import fs  # noqa: F401
from tests.image.test_list_marker import img, make_images  # noqa: F401
from tests.object_store.test_isolation import create, put, store  # noqa: F401

INTERNAL = {"X-Internal-Token": "s3cret"}


@pytest.fixture
def billed(monkeypatch):
    """(id, project, usage) as billing-worker reads it from a client of the service; without the token it gets nothing."""
    def read(client, *kinds, guarded=True):
        monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")
        monkeypatch.setattr(w.catalog, "url", lambda service, interface="internal": "http://testserver")
        monkeypatch.setattr(w.requests, "request", lambda method, url, headers, **kw: client.request(method, url, headers=headers))
        out = []
        for kind in kinds:
            k = w.KINDS[kind]
            if guarded:
                assert client.get(k.path).status_code in (401, 403)
            out.append([(r["id"], r["project_id"], r["usage"]) for r in (w._resource(x, k.usage) for x in w._listing(k))])
            assert all(w._resource(x, k.usage)["created_at"] and w._resource(x, k.usage)["name"] for x in w._listing(k))
        return out
    return read


def test_block_storage(env, billed):  # noqa: F811
    with env.svc.SessionLocal() as db:
        db.add(env.svc.VolumeBackup(id="b1", name="b", volume_id="v1", size_gb=2, status="available", project_id="p1")); db.commit()
    volumes, snapshots, backups = billed(env.client, "volume", "snapshot", "backup", guarded=False)
    assert w._resource(w._listing(w.KINDS["volume"])[0], w.KINDS["volume"].usage)["volume_type"] == "lvm"
    assert volumes == [("v1", "p1", {"volume": 2})] and backups == [("b1", "p1", {"backup": 2})]
    assert sorted(snapshots) == [("s-gone", None, {"snapshot": 2}), ("s1", "p1", {"snapshot": 2})]
    assert env.client.get("/internal/snapshots").status_code in (401, 403) and env.client.get("/internal/backups").status_code in (401, 403)


def test_images_are_all_there_not_one_page(img, billed):  # noqa: F811
    ids = make_images(img, *(f"i{n}" for n in range(60)), visibility="private")
    [images] = billed(img.client, "image")
    assert {i for i, _, _ in images} == set(ids) and {p for _, p, _ in images} == {"p1"}


def test_buckets_with_their_bytes(store, billed):  # noqa: F811
    create(store)
    put(store, "k", b"x" * 1000)
    [buckets] = billed(store.client, "bucket")
    assert [(p, u) for _, p, u in buckets] == [("a", {"object_storage": 0})]
    raw = store.client.get("/internal/buckets", headers=INTERNAL).json()["items"][0]
    assert raw["bytes"] == 1000 and raw["name"] == "photos"


def test_shares(fs, billed):  # noqa: F811
    sn = shares.mk_net(fs)
    shares.activate(fs, sn["id"])
    r = fs.post("/shares", json={"name": "data", "share_network_id": sn["id"], "size_gb": 3})
    assert r.status_code == 201, r.text
    assert billed(fs, "share", guarded=False) == [[(r.json()["id"], "p1", {})]]   # still being made
    with fs.m.SessionLocal() as db:
        db.get(fs.m.Share, r.json()["id"]).status = "available"; db.commit()
    assert billed(fs, "share", guarded=False) == [[(r.json()["id"], "p1", {"share": 3})]]


def test_containers(ct, billed):  # noqa: F811
    containers.beat(ct)
    c = ct.post("/containers", json=containers.BODY).json()
    assert billed(ct, "container", guarded=False) == [[(c["id"], "p1", {})]]
    ct.post("/internal/ct-agent/node1/report", json={"containers": {c["id"]: {"state": "running", "logs": ""}}})
    assert billed(ct, "container", guarded=False) == [[(c["id"], "p1", {"container_vcpu": 0.5, "container_ram": 0.125})]]


def test_file_shares_and_containers_guard_their_lists():
    import services.container.app.main as c
    import services.file_store.app.main as f
    from shared.auth_middleware import require_internal
    for app, path in ((c.app, "/internal/containers"), (f.app, "/internal/shares")):
        [route] = [r for r in app.routes if getattr(r, "path", "") == path]
        assert require_internal in [d.dependency for d in route.dependencies]
