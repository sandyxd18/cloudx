"""A new RBD image gets the exclusive-lock feature next to layering. With it, the guest's Ceph client holds a lock on the
image, and the client of an evacuated guest that opens the image breaks the lock of an owner that has no watch any more
and has that owner blocklisted (seen on the lab). Without it, a node that lost Ceph as well as ha-api leaves nothing for
ha-api's fence to cut off."""
import pytest

from services.block_store_worker.app.drivers import ceph


@pytest.fixture
def rbd(monkeypatch):
    seen = []
    monkeypatch.setattr(ceph, "CEPH_POOL", "volumes")
    monkeypatch.setattr(ceph, "_rbd", lambda *args, **kw: seen.append(list(args)) or "")
    return seen


def test_a_new_image_is_created_with_layering_and_the_exclusive_lock(rbd):
    assert ceph.create("vol-abc", 2) == "rbd:volumes/vol-abc"
    assert rbd == [["create", "volumes/vol-abc", "--size", "2048M", "--image-feature", "layering,exclusive-lock"]]
