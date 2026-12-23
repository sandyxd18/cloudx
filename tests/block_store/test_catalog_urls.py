import pytest
import requests
from shared import catalog
from tests.stack import fresh_service


@pytest.fixture
def block(monkeypatch, tmp_path):
    monkeypatch.setenv("VOLUME_STORE_PATH", str(tmp_path / "volumes"))
    monkeypatch.setenv("STORAGE_LVM_DRIVER", "true")
    return fresh_service("block_store", monkeypatch, tmp_path)


def _capture_get(monkeypatch):
    seen = []

    class Resp:
        status_code = 200
        def raise_for_status(self): pass

        def json(self):
            return {"servers": []}

    monkeypatch.setattr(requests, "get", lambda url, **kw: seen.append(url) or Resp())
    return seen


def _session_with_an_attached_volume(block):
    db = block.SessionLocal()
    db.add(block.models.Volume(id="v", name="v", size_gb=1, status="in-use", attached_to_server_id="s"))
    db.commit()
    return db


def test_compute_url_comes_from_the_catalog(block, monkeypatch):
    monkeypatch.delenv("COMPUTE_API_URL", raising=False)
    asked = []
    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": asked.append(service) or "http://catalog-host:8003")
    seen = _capture_get(monkeypatch)
    db = _session_with_an_attached_volume(block)
    block.service._reconcile_orphan_volumes(db)
    db.close()
    assert asked == ["compute"]
    assert seen == ["http://catalog-host:8003/internal/servers"]


def test_compute_url_override_still_wins(block, monkeypatch):
    monkeypatch.setenv("COMPUTE_API_URL", "http://override-host:1/")
    monkeypatch.setattr(catalog, "_catalog", lambda service: pytest.fail("the override must not consult the catalog"))
    seen = _capture_get(monkeypatch)
    db = _session_with_an_attached_volume(block)
    block.service._reconcile_orphan_volumes(db)
    db.close()
    assert seen == ["http://override-host:1/internal/servers"]


def test_catalog_failure_does_not_break_the_orphan_reconcile(block, monkeypatch):
    monkeypatch.delenv("COMPUTE_API_URL", raising=False)

    def down(service, interface="internal"):
        raise catalog.CatalogError(f"cannot resolve service '{service}'")

    monkeypatch.setattr(catalog, "url", down)
    db = _session_with_an_attached_volume(block)
    block.service._reconcile_orphan_volumes(db)  # logs a warning, like an unreachable compute-api
    db.close()


@pytest.fixture
def casts(block, monkeypatch):
    sent = []

    class FakeRpc:
        def cast(self, routing_key, method, payload):
            sent.append(payload)

        def publish_event(self, *a, **k):
            pass

    monkeypatch.setattr(block.clients, "_rpc", FakeRpc())
    db = block.SessionLocal()
    db.add(block.VolumeType(id="vt", name="default", backend="lvm", is_public=True))
    db.commit()
    db.close()
    return sent


USER = {"project_id": "proj-1", "role": "admin"}


def test_image_volume_hands_the_worker_the_catalog_image_url(block, casts, monkeypatch):
    monkeypatch.delenv("IMAGE_API_URL", raising=False)
    monkeypatch.setattr(catalog, "url", lambda service, interface="internal": f"http://catalog-{service}:8002/")
    looked_up = []

    class Image:
        status_code = 200

        def json(self):
            return {"id": "img1"}

    def get(url, **kw):  # the caller's right to read the image is checked at image-api; auth-api is out of reach
        if "catalog-image" not in url:
            raise requests.ConnectionError(url)
        looked_up.append(url)
        return Image()

    monkeypatch.setattr(requests, "get", get)
    db = block.SessionLocal()
    block.create_volume(block.VolumeIn(name="v1", size_gb=1, image="img1"), USER, db)
    db.close()
    assert looked_up == ["http://catalog-image:8002/images/img1"]
    assert casts[-1]["_image_api_url"] == "http://catalog-image:8002"


def test_blank_volume_does_not_need_the_image_service(block, casts, monkeypatch):
    monkeypatch.delenv("IMAGE_API_URL", raising=False)
    monkeypatch.setattr(catalog, "url", lambda *a, **k: pytest.fail("a blank volume must not resolve the image service"))
    db = block.SessionLocal()
    block.create_volume(block.VolumeIn(name="v2", size_gb=1), USER, db)
    db.close()
    assert casts[-1]["_image_api_url"] is None


def test_image_volume_with_unresolvable_image_service_is_502_and_leaves_no_record(block, casts, monkeypatch):
    from fastapi import HTTPException

    monkeypatch.delenv("IMAGE_API_URL", raising=False)

    def down(service, interface="internal"):
        raise catalog.CatalogError(f"cannot resolve service '{service}'")

    monkeypatch.setattr(catalog, "url", down)
    db = block.SessionLocal()
    with pytest.raises(HTTPException) as exc:
        block.create_volume(block.VolumeIn(name="v3", size_gb=1, image="img1"), USER, db)
    assert exc.value.status_code == 502 and "image" in exc.value.detail
    assert block.get_volume(db, "v3") is None
    db.close()


def test_which_disk_is_which_volume(block, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setenv("INTERNAL_TOKEN", "svc")
    with block.SessionLocal() as db:
        db.add_all([block.models.Volume(id="a", name="a", project_id="p", size_gb=1, status="in-use", attached_to_server_id="s", target_device="/dev/sdb"),
                    block.models.Volume(id="b", name="b", project_id="p", size_gb=1, status="in-use", attached_to_server_id="s"),
                    block.models.Volume(id="c", name="c", project_id="p", size_gb=1, status="available")])
        db.commit()
    client = TestClient(block.app)
    assert client.get("/internal/volumes/attached").status_code == 401
    r = client.get("/internal/volumes/attached", headers={"X-Internal-Token": "svc"})
    assert r.json() == {"volumes": [{"id": "a", "project_id": "p", "server_id": "s", "device": "sdb"}]}
