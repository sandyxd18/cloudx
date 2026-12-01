import json

import pytest

from services.block_store_worker.app import main as w
from services.block_store_worker.app.drivers import ceph


@pytest.fixture
def rbd(monkeypatch):
    seen = []
    monkeypatch.setattr(ceph, "CEPH_POOL", "volumes")
    monkeypatch.setattr(ceph, "_rbd", lambda *a, **k: seen.append(list(a)) or "")
    return seen


def test_deleting_a_ceph_snapshot_removes_the_rbd_snapshot(rbd):
    # a Ceph snapshot is pool/image@snap; the worker used to run `rbd rm pool/snap-xxx`, which removes nothing
    ceph.delete_snapshot("rbd:volumes/vol-abc@snap-123")

    assert rbd[-1] == ["snap", "rm", "volumes/vol-abc@snap-123"]


@pytest.fixture
def cluster(monkeypatch):
    """A fake rbd: `protected` and `children` say what the snapshot looks like, `calls` is what was run."""
    state = {"protected": True, "children": [], "calls": []}

    def fake(*args, **kwargs):
        state["calls"].append(list(args))
        if args[0] == "info":
            return json.dumps({"name": "snap-123", "protected": "true" if state["protected"] else "false"})
        if args[0] == "children":
            return json.dumps([{"pool": "volumes", "pool_namespace": "", "image": c} for c in state["children"]])
        return ""

    monkeypatch.setattr(ceph, "CEPH_POOL", "volumes")
    monkeypatch.setattr(ceph, "_rbd", fake)
    return state


SNAP = "rbd:volumes/vol-abc@snap-123"


def test_a_protected_snapshot_is_unprotected_before_it_is_removed(cluster):
    # restoring from a snapshot protects it (rbd clone needs that); rbd refuses to remove it until it is unprotected
    ceph.delete_snapshot(SNAP)

    run = [c[:2] for c in cluster["calls"] if c[0] in ("snap", "flatten")]
    assert run == [["snap", "unprotect"], ["snap", "rm"]]


def test_an_unprotected_snapshot_is_just_removed(cluster):
    cluster["protected"] = False
    ceph.delete_snapshot(SNAP)

    assert [c[:2] for c in cluster["calls"] if c[0] == "snap"] == [["snap", "rm"]]


def test_volumes_restored_from_the_snapshot_are_flattened_first_so_they_keep_their_data(cluster):
    cluster["children"] = ["vol-r1", "vol-r2"]
    ceph.delete_snapshot(SNAP)

    steps = [c for c in cluster["calls"] if c[0] in ("flatten", "snap")]
    assert steps == [["flatten", "volumes/vol-r1"], ["flatten", "volumes/vol-r2"],
                     ["snap", "unprotect", "volumes/vol-abc@snap-123"], ["snap", "rm", "volumes/vol-abc@snap-123"]]


def test_the_worker_still_forgets_the_snapshot_when_the_backend_refuses(monkeypatch):
    # unchanged on purpose: a backend failure is logged and the record goes, as before
    dropped = []
    monkeypatch.setattr(w, "conductor_delete_snapshot", lambda snapshot_id: dropped.append(snapshot_id))
    monkeypatch.setattr(ceph, "delete_snapshot", lambda path: (_ for _ in ()).throw(RuntimeError("busy")))

    w.handle_delete_snapshot({"snapshot_id": "s-9", "backend": "ceph", "path": SNAP})

    assert dropped == ["s-9"]


def test_the_worker_deletes_a_ceph_snapshot_through_its_stored_path(rbd, monkeypatch):
    dropped = []
    monkeypatch.setattr(w, "conductor_delete_snapshot", lambda snapshot_id: dropped.append(snapshot_id))

    w.handle_delete_snapshot({"snapshot_id": "s-1", "backend": "ceph", "path": "rbd:volumes/vol-abc@snap-s1"})

    assert rbd[-1] == ["snap", "rm", "volumes/vol-abc@snap-s1"]
    assert dropped == ["s-1"]


def test_a_ceph_snapshot_that_never_got_a_path_has_nothing_to_remove(rbd, monkeypatch):
    dropped = []
    monkeypatch.setattr(w, "conductor_delete_snapshot", lambda snapshot_id: dropped.append(snapshot_id))

    w.handle_delete_snapshot({"snapshot_id": "s-2", "backend": "ceph", "path": ""})

    assert rbd == [] and dropped == ["s-2"]
