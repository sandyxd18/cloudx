"""Volumes for containers: who may have a volume, and what a node may ask about it."""
import importlib
import importlib.util
from pathlib import Path

import pytest
import requests
import sqlalchemy as sa
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from fastapi import HTTPException
from fastapi.testclient import TestClient

from shared.auth_middleware import require_internal
from tests.block_store import test_clone

USER, block = test_clone.USER, test_clone.block
C = {"container_id": "c1"}


@pytest.fixture
def api(block, monkeypatch):
    monkeypatch.delenv("CONTAINER_MOUNT_SERVER_VOLUMES", raising=False)
    svc, db, _ = block
    svc.app.dependency_overrides[require_internal] = lambda: None
    client = TestClient(svc.app)
    client.svc, client.db = svc, db
    client.events = []
    monkeypatch.setattr(svc.clients, "publish_event", lambda t, p: client.events.append((t, p)))
    return client


def take(api, ref="v1", cid="c1"):
    return api.post(f"/internal/volumes/{ref}/attach-container", json={"container_id": cid})


def row(api, ref="v1"):
    api.db.expire_all()
    return api.db.get(api.svc.Volume, ref)


def server_attach(api, ref="v1"):
    return api.post(f"/internal/volumes/{ref}/attach-server", json={"server_id": "s1"})


def test_one_container_at_a_time(api):
    assert take(api).status_code == 200
    v = row(api)
    assert (v.status, v.attached_to_container_id, v.used_by, v.attached_to_server_id) == ("in-use", "c1", "container", None)
    from services.block_store.app.serializers import volume_to_os_dict
    assert {k: volume_to_os_dict(v)[k] for k in ("attached_to_container_id", "used_by", "attachments")} == {"attached_to_container_id": "c1", "used_by": "container", "attachments": []}
    assert take(api, cid="c2").status_code == 409 and take(api).status_code == 409
    assert api.post("/internal/volumes/v1/detach-container", json={"container_id": "c2"}).json() == {"detached": False}
    assert row(api).status == "in-use"
    assert api.post("/internal/volumes/v1/detach-container", json=C).json() == {"detached": True}
    assert (row(api).status, row(api).attached_to_container_id) == ("available", None)
    assert take(api, cid="c2").status_code == 200
    assert [t for t, _ in api.events] == ["volume.attach", "volume.detach", "volume.attach"] and api.events[0][1]["container_id"] == "c1"


def test_a_container_volume_never_goes_to_a_server(api):
    take(api)
    assert server_attach(api).status_code == 409
    api.post("/internal/volumes/v1/detach-container", json=C)
    r = server_attach(api)
    assert r.status_code == 409 and "belongs to containers" in r.json()["detail"]
    with pytest.raises(HTTPException) as e:
        api.svc.volume_action("v1", {"os-set_bootable": {"bootable": True}}, USER, api.db)
    assert e.value.status_code == 409
    assert row(api).used_by == "container"


def test_it_is_not_moved_while_a_container_has_it(api):
    take(api)
    with pytest.raises(HTTPException) as e:
        api.svc.volume_action("v1", {"os-migrate_volume": {"host": "ceph"}}, USER, api.db)
    assert e.value.status_code == 409 and "container" in e.value.detail
    with pytest.raises(HTTPException) as e:
        api.svc.volume_action("v1", {"os-extend_volume": {"new_size": 9}}, USER, api.db)
    assert e.value.status_code == 409


def test_a_server_volume_never_goes_to_a_container(api):
    assert server_attach(api).status_code == 200
    api.post("/internal/volumes/v1/detach-server")
    r = take(api)
    assert r.status_code == 409 and "used by a server" in r.json()["detail"]


def test_an_operator_who_trusts_everybody(api, monkeypatch):
    monkeypatch.setenv("CONTAINER_MOUNT_SERVER_VOLUMES", "true")
    server_attach(api)
    api.post("/internal/volumes/v1/detach-server")
    assert take(api).status_code == 200 and row(api).used_by == "server"   # still, when the operator changes their mind


@pytest.mark.parametrize("what, detail", [({"backend": "nfs"}, "backend nfs"), ({"multiattach": True}, "multiattach"),
                                          ({"bootable": True}, "bootable"), ({"status": "migrating"}, "migrating")])
def test_volumes_that_a_container_cannot_have(api, what, detail):
    for k, v in what.items():
        setattr(row(api), k, v)
    api.db.commit()
    r = take(api)
    assert r.status_code == 409 and detail in r.json()["detail"] and row(api).attached_to_container_id is None


def test_a_copy_is_what_its_source_was(api):
    svc, db = api.svc, api.db
    make = lambda **k: svc.create_volume(svc.VolumeIn(size_gb=5, **k), USER, db)["id"]   # noqa: E731
    assert row(api, make(name="blank")).used_by is None
    server_attach(api)
    api.post("/internal/volumes/v1/detach-server")
    assert row(api, make(name="a", source_volume="src")).used_by == "server" == row(api, make(name="b", snapshot="snap")).used_by
    v = row(api)
    v.used_by, v.filesystem = "container", "ext4"
    db.commit()
    a, b = row(api, make(name="c", source_volume="src")), row(api, make(name="d", snapshot="snap"))
    assert (a.used_by, a.filesystem, b.used_by, b.filesystem) == ("container", "ext4", "container", None)


def test_a_backup_and_its_restore(api):
    svc, db = api.svc, api.db
    v = row(api)
    v.used_by, v.filesystem = "container", "ext4"
    db.commit()
    b = svc.backup_volume("src", svc.BackupIn(name="b1"), USER, db)
    db.get(svc.VolumeBackup, b["id"]).status = "available"
    db.commit()
    made = row(api, svc.restore_backup(b["id"], svc.RestoreIn(name="r"), USER, db)["id"])
    assert (made.used_by, made.filesystem) == ("container", "ext4")


def test_a_node_hears_only_about_the_volume_of_its_container(api):
    v = row(api)
    v.host, v.encryption_key_id = "st1", "key-1"
    api.db.commit()
    assert api.get("/internal/volumes/v1/for-container/c1").status_code == 409
    take(api)
    got = api.get("/internal/volumes/v1/for-container/c1").json()
    assert {k: got[k] for k in ("path", "backend", "host", "filesystem", "encryption_key_id", "used_by")} == {
        "path": "/dev/vg/src", "backend": "lvm", "host": "st1", "filesystem": None, "encryption_key_id": "key-1", "used_by": "container"}
    assert api.get("/internal/volumes/v1/for-container/c2").status_code == 409
    assert api.post("/internal/volumes/v1/formatted", json={"container_id": "c2"}).status_code == 409
    api.post("/internal/volumes/v1/formatted", json=C)
    assert api.get("/internal/volumes/v1/for-container/c1").json()["filesystem"] == "ext4"


def test_a_node_reaches_a_volume_of_another_node(api, monkeypatch):
    calls = []
    monkeypatch.setattr(api.svc.clients, "call_worker", lambda host, method, payload, timeout=30: calls.append((host, method, payload)) or {"portal": "p"})
    row(api).host = "st1"
    api.db.commit()
    body = {**C, "initiator_iqn": "iqn.x"}
    assert api.post("/internal/volumes/v1/export-container", json=body).status_code == 409
    take(api)
    assert api.post("/internal/volumes/v1/export-container", json=body).json() == {"portal": "p"}
    api.post("/internal/volumes/v1/unexport-container", json=body)
    assert calls == [("st1", m, {"volume_id": "v1", "initiator_iqn": "iqn.x"}) for m in ("export_volume", "unexport_volume")]

    def away(*a, **k):
        raise RuntimeError("no answer")
    monkeypatch.setattr(api.svc.clients, "call_worker", away)
    r = api.post("/internal/volumes/v1/export-container", json=body)
    assert r.status_code == 502 and "st1" in r.json()["detail"]


@pytest.mark.parametrize("code, freed", [(404, True), (200, False), (500, False)])
def test_a_user_gets_a_volume_back_only_when_its_container_is_gone(api, monkeypatch, code, freed):
    volumes = importlib.import_module("services.block_store.app.routers.volumes")
    take(api)

    def answer(url, **kw):
        assert url.endswith("/internal/containers/c1")
        r = requests.Response()
        r.status_code = code
        return r
    monkeypatch.setattr(volumes.requests, "get", answer)
    monkeypatch.setattr(volumes.catalog, "url", lambda s: "http://ct.test")
    if freed:
        volumes.detach_volume("v1", USER, api.db)
    else:
        with pytest.raises(HTTPException) as e:
            volumes.detach_volume("v1", USER, api.db)
        assert e.value.status_code == (409 if code == 200 else 502)
    assert (row(api).status == "available") is freed


def test_an_admin_can_free_it_and_the_reconciler_leaves_it_alone(api, monkeypatch):
    take(api)
    service = importlib.import_module("services.block_store.app.service")
    monkeypatch.setattr(service.servers, "all_servers", lambda *a, **k: [])
    service._reconcile_orphan_volumes(api.db)
    assert row(api).attached_to_container_id == "c1"
    volumes = importlib.import_module("services.block_store.app.routers.volumes")
    volumes.force_detach_volume("v1", USER, api.db)
    assert (row(api).status, row(api).attached_to_container_id) == ("available", None)


def test_the_migration_counts_what_is_there_as_used_by_a_server(tmp_path):
    path = Path(__file__).resolve().parents[2] / "services/block_store/migrations/versions/block_store_0012_container_volumes.py"
    spec = importlib.util.spec_from_file_location("m12", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    engine = sa.create_engine(f"sqlite:///{tmp_path / 'm.sqlite'}")
    with engine.begin() as c:
        for t in ("block_store_volumes", "block_store_backups"):
            c.execute(sa.text(f"CREATE TABLE {t} (id TEXT)"))
            c.execute(sa.text(f"INSERT INTO {t} VALUES ('old')"))
        with Operations.context(MigrationContext.configure(c)):
            m.upgrade()
            c.execute(sa.text("INSERT INTO block_store_volumes (id) VALUES ('new')"))
            m.upgrade()   # twice does no harm
        assert dict(c.execute(sa.text("SELECT id, used_by FROM block_store_volumes")).all()) == {"old": "server", "new": None}
        assert c.execute(sa.text("SELECT used_by FROM block_store_backups")).scalar() == "server"
