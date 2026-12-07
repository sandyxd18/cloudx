"""A volume that moved online and has snapshots on its old LVM or Ceph: the old volume is kept under another name, because the
snapshots depend on it, and goes when the last of them is deleted."""
import pytest

from services.block_store_worker.app import main as worker
from services.block_store_worker.app.drivers import ceph, lvm

VOLUME_ID = "11111111-2222-3333-4444-555555555555"
NAME = "vol-111111112222333344445555"
KEPT = "old-111111112222333344445555-abcd1234"


@pytest.fixture
def env(monkeypatch):
    class Env:
        calls, snaps, rpc_error = [], {}, None
    e = Env()
    e.calls, e.snaps = [], {}

    class Rpc:
        def cast(self, queue, method, payload):
            e.calls.append(("cast", method, payload))

        def call(self, queue, method, payload, timeout=30):
            e.calls.append(("call", queue, method, payload))
            if e.rpc_error:
                raise e.rpc_error
            return {"ok": True}
    monkeypatch.setattr(worker, "_rpc", Rpc())
    monkeypatch.setattr(worker, "BLOCK_STORE_HOST", "stor01")
    monkeypatch.setattr(worker, "ISCSI_EXPORT", True)
    monkeypatch.setattr(worker.iscsi, "remove", lambda lv: e.calls.append(("iscsi.remove", lv)))
    monkeypatch.setattr(worker, "conductor_update_volume", lambda vid, f: e.calls.append(("record", f["backend"])))
    monkeypatch.setattr(worker, "conductor_delete_snapshot", lambda sid: e.calls.append(("gone", sid)))
    for driver, label in ((lvm, "lvm"), (ceph, "ceph")):
        monkeypatch.setattr(driver, "has_snapshots", lambda name, label=label: e.snaps.get((label, name), False), raising=False)
        monkeypatch.setattr(driver, "rename", lambda old, new, label=label: e.calls.append((f"{label}.rename", old, new)), raising=False)
        monkeypatch.setattr(driver, "delete", lambda name, label=label: e.calls.append((f"{label}.delete", name)))
    monkeypatch.setattr(ceph, "delete_snapshot", lambda path: e.calls.append(("ceph.snap rm", path)))
    return e


def names(e):
    return [c[0] for c in e.calls]


def finish(old="lvm", new="ceph", **kw):
    worker.handle_finish_online_migration({"volume_id": VOLUME_ID, "old": {"backend": old, "path": "x", "host": "stor01" if old == "lvm" else None},
                                           "new": {"path": "y", "backend": new, "host": None}, **kw})


@pytest.mark.parametrize("old,new", [("lvm", "ceph"), ("ceph", "lvm"), ("lvm", "lvm")])
def test_an_old_volume_with_snapshots_is_renamed_and_not_deleted(env, old, new):
    env.snaps[(old, NAME)] = True
    finish(old, new)
    [(_, was, kept)] = [c for c in env.calls if c[0] == f"{old}.rename"]
    assert was == NAME and kept.startswith("old-111111112222333344445555-")
    [(_, queue, method, body)] = [c for c in env.calls if c[0] == "call"]
    assert (queue, method) == ("conductor", "keep_moved_volume")
    assert body == {"volume_id": VOLUME_ID, "backend": old, "host": "stor01" if old == "lvm" else None, "name": NAME, "kept_volume": kept}
    assert f"{old}.delete" not in names(env)
    assert names(env)[-1] == "record"   # the volume stays `migrating`, so nothing touches its snapshots, until they are recorded
    if old == "lvm":
        assert names(env).index("iscsi.remove") < names(env).index("lvm.rename")


def test_an_old_volume_without_snapshots_is_deleted_as_before(env):
    finish()
    assert names(env) == ["record", "iscsi.remove", "lvm.delete"]


def test_an_old_volume_whose_snapshots_cannot_be_read_is_neither_deleted_nor_renamed(env, monkeypatch):
    monkeypatch.setattr(lvm, "has_snapshots", lambda name: 1 / 0)
    finish()
    assert "record" in names(env) and not {"lvm.delete", "lvm.rename"} & set(names(env))


def test_a_rename_the_conductor_did_not_record_is_undone(env):
    env.snaps[("lvm", NAME)] = True
    env.rpc_error = TimeoutError("no answer")
    finish()
    there, back = [c[1:] for c in env.calls if c[0] == "lvm.rename"]
    assert back == there[::-1]
    assert "record" in names(env) and "lvm.delete" not in names(env)


def test_after_a_failure_past_the_pivot_the_old_volume_keeps_its_name_and_the_snapshots_their_node(env):
    env.snaps[("lvm", NAME)] = True
    finish(keep_source=True, warning="w")
    [(_, _, method, body)] = [c for c in env.calls if c[0] == "call"]
    assert method == "keep_moved_volume" and body["kept_volume"] is None and body["host"] == "stor01"
    assert "lvm.rename" not in names(env) and "lvm.delete" not in names(env)


def test_the_old_file_of_an_nfs_volume_goes_its_snapshots_stand_alone(env, monkeypatch):
    monkeypatch.setattr(worker.nfs, "delete", lambda name: env.calls.append(("nfs.delete", name)))
    finish("nfs", "ceph")
    assert names(env) == ["record", "nfs.delete"]


# ── the last snapshot goes ────────────────────────────────────────────────────

def delete(backend="lvm", kept=KEPT):
    path = "/dev/vg/snap-1" if backend == "lvm" else f"rbd:volumes/{KEPT}@snap-1"
    worker.handle_delete_snapshot({"snapshot_id": "s1", "backend": backend, "path": path, "kept_volume": kept})


@pytest.mark.parametrize("backend", ["lvm", "ceph"])
def test_the_kept_volume_goes_with_its_last_snapshot(env, backend):
    delete(backend)
    assert (f"{backend}.delete", KEPT) in env.calls and env.calls[-1] == ("gone", "s1")


@pytest.mark.parametrize("backend", ["lvm", "ceph"])
def test_the_kept_volume_stays_while_another_snapshot_needs_it(env, backend):
    env.snaps[(backend, KEPT)] = True
    delete(backend)
    assert (f"{backend}.delete", KEPT) not in env.calls and env.calls[-1] == ("gone", "s1")


def test_the_kept_volume_stays_when_its_snapshots_cannot_be_read(env, monkeypatch):
    monkeypatch.setattr(lvm, "has_snapshots", lambda name: 1 / 0)
    delete()
    assert ("lvm.delete", KEPT) not in env.calls and env.calls[-1] == ("gone", "s1")


@pytest.mark.parametrize("kept", [None, NAME, "", "rep-x"])
def test_only_a_volume_kept_by_a_move_is_deleted(env, kept):
    delete(kept=kept)
    assert [c for c in env.calls if c[0] == "lvm.delete"] == [("lvm.delete", "snap-1")]


# ── moving back ───────────────────────────────────────────────────────────────

def test_a_volume_does_not_replace_an_lv_of_its_name(env, monkeypatch):
    """lvm.create removes one, with its snapshots: it is an old volume that could not be renamed or was kept after a failure."""
    monkeypatch.setattr(lvm, "exists", lambda name: True)
    monkeypatch.setattr(lvm, "create", lambda *a, **k: env.calls.append(("lvm.create",)))
    errors = []
    monkeypatch.setattr(worker, "_online_error", lambda vid, why: errors.append(why))
    worker.handle_migrate_volume_online({"volume_id": VOLUME_ID, "backend": "ceph", "target_backend": "lvm", "size_gb": 1, "compute_host": "c"})
    assert "already has" in errors[0] and "lvm.create" not in names(env)


# ── the drivers ───────────────────────────────────────────────────────────────

@pytest.mark.parametrize("out,found", [("  vol-a\n  snap-1 vol-a\n", True), ("  vol-a\n  snap-1 vol-ab\n", False), ("", False)])
def test_lvm_has_snapshots_reads_the_origin_of_every_lv(monkeypatch, out, found):
    seen = []
    monkeypatch.setattr(lvm, "vg_name", lambda: "vg")
    monkeypatch.setattr(lvm, "_run", lambda cmd, **k: seen.append((cmd, k)) or out)
    assert lvm.has_snapshots("vol-a") is found
    # the worker's environment has LVM_VG_NAME, which lvs takes for the VG: a VG named as an argument is then read as an LV
    assert "vg" not in seen[0][0] and "vg_name=vg" in seen[0][0]
    assert seen[0][1].get("check", True) is True   # an lvs that fails must not read as no snapshots


def test_ceph_has_snapshots(monkeypatch):
    monkeypatch.setattr(ceph, "pool", lambda: "volumes")
    for answer, found in (([{"name": "snap-1"}], True), ([], False), (None, False)):
        monkeypatch.setattr(ceph, "_rbd_json", lambda *a, answer=answer: answer)
        assert ceph.has_snapshots("vol-a") is found
