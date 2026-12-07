import pytest

from services.block_store_worker.app import main as w


@pytest.fixture
def calls(monkeypatch):
    c = []
    monkeypatch.setattr(w, "_mc_alias", lambda: None)
    monkeypatch.setattr(w, "_mc", lambda *a, **k: c.append(("upload",)))
    monkeypatch.setattr(w, "conductor_update_backup", lambda *a: c.append(("ok",)))
    monkeypatch.setattr(w, "conductor_mark_backup_error", lambda *a: c.append(("err",)))
    monkeypatch.setattr(w.lvm, "snapshot", lambda lv, snap, gb: c.append(("snap", lv, gb)) or f"/dev/vg/{snap}")
    monkeypatch.setattr(w.lvm, "delete", lambda name: c.append(("del", name)))
    monkeypatch.setattr(w, "_export_volume_to_file", lambda path, backend, dest: c.append(("export", path)))
    return c


ARGS = {"backup_id": "bk-1", "volume_path": "/dev/vg/vol-abc", "backend": "lvm", "size_gb": 10, "object_key": "k"}


def test_lvm_backup_exports_a_snapshot_and_removes_it(calls):
    w.handle_backup_volume(ARGS)
    names = [x[0] for x in calls]
    assert names == ["snap", "export", "upload", "del", "ok"]   # done once the volume is free again
    snap = next(x for x in calls if x[0] == "snap")
    assert snap[1] == "vol-abc" and snap[2] == 2  # 20% copy-on-write space
    assert next(x for x in calls if x[0] == "export")[1].startswith("/dev/vg/snap-")
    assert next(x for x in calls if x[0] == "del")[1].startswith("snap-")


def test_snapshot_is_removed_when_the_export_fails(calls, monkeypatch):
    def boom(*a):
        raise RuntimeError("disk")
    monkeypatch.setattr(w, "_export_volume_to_file", boom)
    w.handle_backup_volume(ARGS)
    assert ("err",) in calls and any(x[0] == "del" for x in calls)


@pytest.fixture
def ceph_calls(calls, monkeypatch):
    monkeypatch.setattr(w.ceph, "snapshot", lambda img, snap, gb=0: calls.append(("snap", img)) or f"rbd:p/{img}@{snap}")
    monkeypatch.setattr(w.ceph, "delete_snapshot", lambda path: calls.append(("del", path)))
    return calls


CEPH = {**ARGS, "backend": "ceph", "volume_path": "rbd:p/vol-abc"}


def test_ceph_backup_exports_a_snapshot_and_removes_it(ceph_calls):
    # `rbd export` of the image itself reads what the guest writes meanwhile
    w.handle_backup_volume(CEPH)
    assert [x[0] for x in ceph_calls] == ["snap", "export", "upload", "del", "ok"]   # done once the volume is free again
    exported = ceph_calls[1][1]
    assert ceph_calls[0][1] == "vol-abc" and exported.startswith("rbd:p/vol-abc@snap-") and ceph_calls[3][1] == exported


def test_the_ceph_snapshot_is_removed_when_the_export_fails(ceph_calls, monkeypatch):
    def boom(*a):
        raise RuntimeError("disk")
    monkeypatch.setattr(w, "_export_volume_to_file", boom)
    w.handle_backup_volume(CEPH)
    assert [x[0] for x in ceph_calls] == ["snap", "del", "err"]


def test_a_ceph_snapshot_that_could_not_be_made_is_not_removed(ceph_calls, monkeypatch):
    def boom(*a):
        raise RuntimeError("no cluster")
    monkeypatch.setattr(w.ceph, "snapshot", boom)
    w.handle_backup_volume(CEPH)
    assert ceph_calls == [("err",)]


def test_rbd_export_takes_the_snapshot(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(w, "run", lambda cmd, **k: seen.append(cmd))
    w._export_volume_to_file("rbd:volumes/vol-abc@snap-1", "ceph", str(tmp_path / "x"))
    assert "vol-abc@snap-1" in seen[0]
