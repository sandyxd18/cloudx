"""Making a volume from an image in block-store-worker: on Ceph a clone of the image's base (made once), elsewhere a
conversion of the image file from the node cache; a volume smaller than the image is refused; the base goes when the
image is gone and the last volume made from it is deleted (or the reconciler finds it so)."""
import hashlib
import io
from datetime import datetime, timedelta

import pytest

from services.block_store_worker.app import images, main as worker
from services.block_store_worker.app.drivers import ceph
from services.block_store_worker.app.image_cache import ImageCache
from tests.block_store_worker.fake_rbd import GB, install

DATA = b"x" * 1024
IMAGE = {"id": "11111111-2222-3333-4444-555555555555", "size": len(DATA), "checksum": hashlib.sha256(DATA).hexdigest()}
BASE = ceph.base_name(IMAGE["id"])
URL = "http://image.test"


@pytest.fixture
def env(monkeypatch, tmp_path):
    rbd = install(monkeypatch)
    monkeypatch.setenv("STORAGE_CEPH_RBD_DRIVER", "true")   # a node with Ceph: the sweep looks at the bases
    state = {"downloads": 0, "existing": {IMAGE["id"]}, "virtual": GB // 2, "updates": [], "errors": []}

    def fetcher(image, url):
        def write(fh):
            state["downloads"] += 1
            fh.write(DATA)
        return write

    def converted(cmd):   # qemu-img convert: the source is a cache file now, of the image's virtual size
        rbd.sources.setdefault(cmd[-2], state["virtual"])
        return rbd.qemu_img(cmd)

    monkeypatch.setattr(ceph, "run", lambda cmd, **kw: converted(list(cmd)))
    monkeypatch.setattr(images, "fetcher", fetcher)
    monkeypatch.setattr(images, "record", lambda ref, url: dict(IMAGE))
    monkeypatch.setattr(images, "gone", lambda image_id, url: image_id not in state["existing"])
    monkeypatch.setattr(images, "inspect", lambda path: {"virtual-size": state["virtual"], "format": "qcow2"})
    monkeypatch.setattr(images, "CACHE", ImageCache(str(tmp_path / "cache"), 10 * GB))
    monkeypatch.setattr(images, "CEPH_IMAGE_CLONE", True)
    monkeypatch.setattr(worker, "_image_api_url", lambda args: URL)
    monkeypatch.setattr(worker, "conductor_update_volume", lambda vid, fields: state["updates"].append((vid, fields)))
    monkeypatch.setattr(worker, "conductor_mark_volume_error", lambda vid, msg: state["errors"].append((vid, msg)))
    monkeypatch.setattr(worker, "conductor_delete_volume", lambda vid: None)
    return rbd, state


def create(volume_id, backend="ceph", size_gb=1):
    worker.handle_create_volume({"volume_id": volume_id, "backend": backend, "size_gb": size_gb, "image_ref": "cirros"})


def lv(volume_id):
    return worker._lv_name(volume_id)


def test_the_second_volume_of_an_image_is_a_clone_with_no_download(env):
    rbd, state = env
    create("v1")
    create("v2")

    assert state["errors"] == [] and state["downloads"] == 1
    assert rbd.images[lv("v1")].parent == (BASE, "base") and rbd.images[lv("v2")].parent == (BASE, "base")
    assert [a[0] for a in rbd.log if isinstance(a, list) and a and a[0] == "qemu-img"] == ["qemu-img"]   # one conversion
    assert state["updates"][-1] == ("v2", {"status": "available", "path": f"rbd:volumes/{lv('v2')}", "error_message": None})


def test_a_base_made_from_another_version_of_the_image_is_not_used(env):
    rbd, state = env
    create("v1")
    rbd.images[BASE].meta["cloudx.checksum"] = "0" * 64
    create("v2")

    assert state["errors"] == []
    assert rbd.images[lv("v2")].parent is None   # a full copy


def test_with_cloning_off_every_volume_is_a_full_copy(env, monkeypatch):
    rbd, state = env
    monkeypatch.setattr(images, "CEPH_IMAGE_CLONE", False)
    create("v1")
    create("v2")

    assert BASE not in rbd.images and rbd.images[lv("v1")].parent is None
    assert state["downloads"] == 1   # the node cache still saves the second download


@pytest.mark.parametrize("backend", ["ceph", "lvm", "nfs"])
def test_a_volume_smaller_than_the_image_is_refused(env, monkeypatch, backend):
    rbd, state = env
    state["virtual"] = 3 * GB
    made = []
    monkeypatch.setattr(worker.lvm, "create_from_source", lambda *a: made.append(a) or "/dev/vg/x")
    monkeypatch.setattr(worker.nfs, "create_from_source", lambda *a: made.append(a) or "/nfs/x")
    create("v1", backend=backend, size_gb=2)

    assert len(state["errors"]) == 1 and "smaller than the image" in state["errors"][0][1]
    assert made == [] and lv("v1") not in rbd.images


@pytest.mark.parametrize("backend", ["lvm", "nfs"])
def test_lvm_and_nfs_convert_from_the_cached_file(env, monkeypatch, backend):
    _, state = env
    sources = []
    monkeypatch.setattr(worker.lvm, "create_from_source", lambda name, src, gb: sources.append(open(src, "rb").read()) or "/dev/vg/x")
    monkeypatch.setattr(worker.nfs, "create_from_source", lambda name, src, gb: sources.append(open(src, "rb").read()) or "/nfs/x")
    create("v1", backend=backend)
    create("v2", backend=backend)

    assert sources == [DATA, DATA] and state["downloads"] == 1 and state["errors"] == []


def test_deleting_the_last_clone_of_a_deleted_image_removes_the_base(env):
    rbd, state = env
    create("v1")
    create("v2")
    state["existing"].clear()   # the image was deleted while volumes depend on it

    worker.handle_delete_volume({"volume_id": "v1", "backend": "ceph"})
    assert BASE in rbd.images
    worker.handle_delete_volume({"volume_id": "v2", "backend": "ceph"})
    assert BASE not in rbd.images and rbd.images == {}


def test_the_base_of_an_image_that_still_exists_stays(env):
    rbd, state = env
    create("v1")
    worker.handle_delete_volume({"volume_id": "v1", "backend": "ceph"})
    assert list(rbd.images) == [BASE]


def test_deleting_a_volume_that_is_no_clone_does_not_ask_image_api(env, monkeypatch):
    rbd, _ = env
    ceph.create(lv("v9"), 1)
    monkeypatch.setattr(images, "gone", lambda *a: pytest.fail("not a clone of a base"))
    worker.handle_delete_volume({"volume_id": "v9", "backend": "ceph"})
    assert rbd.images == {}


def test_the_sweep_removes_unused_bases_of_deleted_images_and_their_cached_files(env, tmp_path):
    rbd, state = env
    create("v1")
    worker.handle_delete_volume({"volume_id": "v1", "backend": "ceph"})
    state["existing"].clear()

    images.sweep(URL)

    assert rbd.images == {}
    assert not list((tmp_path / "cache").glob("*.img"))


def test_the_sweep_keeps_a_base_with_clones_and_an_image_that_exists(env, tmp_path):
    rbd, state = env
    create("v1")
    images.sweep(URL)
    state["existing"].clear()
    images.sweep(URL)

    assert BASE in rbd.images   # v1 still depends on it
    assert list((tmp_path / "cache").glob("*.img")) == []   # the cached file of a deleted image goes anyway


def test_the_sweep_drops_a_half_made_base_only_when_it_is_old(env, monkeypatch):
    rbd, _ = env
    ceph.create(f"{BASE}-tmp-aaaa", 1)
    ceph.create(f"{BASE}-tmp-bbbb", 1)
    now = datetime.now()
    ages = {f"{BASE}-tmp-aaaa": now - timedelta(hours=7), f"{BASE}-tmp-bbbb": now - timedelta(minutes=5)}
    monkeypatch.setattr(ceph, "created_at", lambda name: ages.get(name))

    images.sweep(URL)

    assert sorted(rbd.images) == [f"{BASE}-tmp-bbbb"]   # still being made, perhaps by another worker


def test_the_sweep_without_ceph_only_looks_at_the_cache(env, monkeypatch):
    monkeypatch.setattr(images, "ceph_enabled", lambda: False)
    monkeypatch.setattr(ceph, "list_bases", lambda: pytest.fail("no Ceph on this node"))
    images.sweep(URL)


def test_record_and_fetcher_use_the_internal_token(monkeypatch):
    monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")
    calls = []

    class Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return dict(IMAGE)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_content(self, chunk_size=0):
            return iter([DATA])

    monkeypatch.setattr(images.requests, "get", lambda url, **kw: calls.append((url, kw["headers"])) or Resp())
    assert images.record("cirros", URL) == IMAGE
    out = io.BytesIO()
    images.fetcher(IMAGE, URL)(out)
    assert out.getvalue() == DATA
    assert calls == [(f"{URL}/images/cirros", {"X-Internal-Token": "s3cret"}),
                     (f"{URL}/images/{IMAGE['id']}/download", {"X-Internal-Token": "s3cret"})]


@pytest.mark.parametrize("status, expected", [(404, True), (200, False), (500, False), (None, False)])
def test_an_image_is_gone_only_on_a_404(monkeypatch, status, expected):
    def get(url, **kw):
        if status is None:
            raise images.requests.ConnectionError("down")
        return type("R", (), {"status_code": status})()

    monkeypatch.setattr(images.requests, "get", get)
    assert images.gone("i1", URL) is expected


def test_virtual_size_reads_qemu_img_info(monkeypatch):
    monkeypatch.setattr(images.disk_image, "check_header", lambda path: None)   # there is no such file
    monkeypatch.setattr(images.disk_image, "output", lambda cmd, **kw: '{"virtual-size": 117440512, "format": "qcow2"}')
    assert images.virtual_size("/x") == 117440512


def test_the_reconciler_sweeps_with_the_catalogs_image_api(monkeypatch):
    from services.block_store_worker.app import reconciler
    from shared import catalog

    swept = []
    monkeypatch.setattr(images, "sweep", lambda url: swept.append(url))
    monkeypatch.setattr(catalog, "url", lambda service: "http://img-cat:8002/")
    reconciler.reconcile_images()
    assert swept == ["http://img-cat:8002"]


def test_the_reconciler_skips_the_sweep_without_image_api(monkeypatch):
    from services.block_store_worker.app import reconciler
    from shared import catalog

    def no_catalog(service):
        raise catalog.CatalogError("cannot resolve service 'image'")

    monkeypatch.setattr(catalog, "url", no_catalog)
    monkeypatch.setattr(images, "sweep", lambda url: pytest.fail("nothing to ask"))
    reconciler.reconcile_images()
