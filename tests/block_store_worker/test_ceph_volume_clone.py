"""Cloning a Ceph volume copies the image with `rbd cp`. It used to protect a snapshot `clone-src-…` that nobody had created, so
every volume-to-volume clone on Ceph ended in error ("protecting snap failed: No such file or directory")."""
import pytest

from services.block_store_worker.app import main as w
from services.block_store_worker.app.drivers import ceph


@pytest.fixture
def rbd(monkeypatch):
    seen = []
    monkeypatch.setattr(ceph, "CEPH_POOL", "volumes")
    monkeypatch.setattr(ceph, "_rbd", lambda *a, **k: seen.append(list(a)) or "")
    return seen


def test_copy_runs_rbd_cp_between_the_two_images(rbd):
    assert ceph.copy("vol-src", "vol-dst") == "rbd:volumes/vol-dst"
    assert rbd == [["cp", "volumes/vol-src", "volumes/vol-dst"]]


def test_a_ceph_volume_clone_copies_the_source_and_protects_nothing(rbd, monkeypatch):
    done = []
    monkeypatch.setattr(ceph, "size_bytes", lambda name: 2 * 2 ** 30)
    monkeypatch.setattr(w, "conductor_update_volume", lambda vid, f: done.append(f))
    monkeypatch.setattr(w, "conductor_mark_volume_error", lambda vid, msg: done.append(("error", msg)))

    w.handle_create_volume({"volume_id": "abc", "size_gb": 2, "backend": "ceph",
                            "source_volume_id": "src", "source_path": "rbd:volumes/vol-src"})

    assert rbd == [["cp", "volumes/vol-src", "volumes/vol-abc"]]
    assert done[-1]["status"] == "available" and done[-1]["path"] == "rbd:volumes/vol-abc"
