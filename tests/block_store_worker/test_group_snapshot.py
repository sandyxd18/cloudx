"""A consistent group snapshot: the guests of the group's volumes are paused, every volume is snapshotted (an NFS disk in use
is copied by its compute node, from the moment its copy begins), then the guests are resumed, whatever happened."""
import pytest

from services.block_store_worker.app import main as w

DOM1 = {"host": "comp01", "libvirt_domain_name": "dom1"}
DOM2 = {"host": "comp02", "libvirt_domain_name": "dom2"}


def member(sid, backend, host=None, server=None, path=None):
    m = {"snapshot_id": sid, "name": f"gs-{sid}", "volume_id": f"v-{sid}", "backend": backend, "cow_gb": 1, "host": host,
         "volume_path": path or {"lvm": f"/dev/vg/vol-{sid}", "ceph": f"volumes/vol-{sid}"}.get(backend, f"/nfs/vol-{sid}.qcow2")}
    if server:
        m["server"] = {**server, "volume_id": f"v-{sid}", "target_dev": f"sd{sid}"}
    return m


@pytest.fixture
def env(monkeypatch, tmp_path):
    events, done = [], {}
    paused = {"dom1": True, "dom2": True}
    answers = {}   # method -> list of replies (or exceptions) to give, in order

    def call(queue, method, args, timeout=30):
        name = args.get("libvirt_domain_name") or args.get("snapshot_id") or args.get("path")
        events.append((method, queue, name))
        if answers.get(method):
            answer = answers[method].pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        if method == "freeze_guest":
            assert args["max_seconds"] == w.GROUP_FREEZE_MAX_SECONDS
            return {"paused": paused[args["libvirt_domain_name"]]}
        if method == "thaw_guest":
            return {"resumed": True}
        if method == "take_snapshot":
            return {"path": f"/dev/vg/snap-{args['snapshot_id']}"}
        if method == "start_disk_backup":
            return {"state": "running"}
        if method == "disk_backup_status":
            return {"state": "done"} if events.count((method, queue, name)) > 1 else {"state": "running", "begun": True}
        raise AssertionError(method)

    monkeypatch.setattr(w._rpc, "call", call)
    monkeypatch.setattr(w, "BLOCK_STORE_HOST", "st1")
    monkeypatch.setattr(w, "NFS_BACKUP_POLL", 0)
    monkeypatch.setattr(w.nfs, "STORAGE_NFS_DIR", str(tmp_path))
    monkeypatch.setattr(w.lvm, "snapshot", lambda lv, snap, cow: events.append(("lvm", lv)) or f"/dev/vg/{snap}")
    monkeypatch.setattr(w.ceph, "snapshot", lambda img, snap, cow: events.append(("ceph", img)) or f"volumes/{img}@{snap}")
    monkeypatch.setattr(w.nfs, "snapshot", lambda lv, snap, cow: events.append(("nfs-copy", lv)) or f"/nfs/{snap}.qcow2")
    monkeypatch.setattr(w, "conductor_update_snapshot", lambda sid, f: done.__setitem__(sid, ("available", f["path"])))
    monkeypatch.setattr(w, "conductor_mark_snapshot_error", lambda sid, msg: done.__setitem__(sid, ("error", msg)))

    class Env:
        pass
    e = Env()
    e.events, e.done, e.paused, e.answers = events, done, paused, answers
    return e


def run(members, guests=()):
    w.handle_create_group_snapshot({"group_snapshot_id": "gs-1", "members": members, "guests": list(guests)})


def kinds(env):
    return [e[0] if e[0] in ("lvm", "ceph", "nfs-copy") else f"{e[0]}:{e[2]}" for e in env.events]


def test_the_guests_are_paused_while_every_volume_is_snapshotted(env):
    run([member("a", "lvm", host="st1"), member("b", "ceph")], [DOM1, DOM2])
    assert kinds(env) == ["freeze_guest:dom1", "freeze_guest:dom2", "lvm", "ceph", "thaw_guest:dom1", "thaw_guest:dom2"]
    assert env.events[0][1] == w.host_queue("compute", "comp01") and env.events[-1][1] == w.host_queue("compute", "comp02")
    assert env.done == {"a": ("available", "/dev/vg/" + w._snap_lv_name("a")), "b": ("available", f"volumes/vol-b@{w._snap_lv_name('b')}")}


def test_an_lvm_volume_of_another_node_is_snapshotted_by_that_nodes_worker(env):
    run([member("a", "lvm", host="st2")], [DOM1])
    assert kinds(env) == ["freeze_guest:dom1", "take_snapshot:a", "thaw_guest:dom1"]
    assert env.events[1][1] == w.host_queue("block-store", "st2")
    assert env.done == {"a": ("available", "/dev/vg/snap-a")}


def test_a_guest_that_was_not_running_is_not_resumed(env):
    env.paused["dom1"] = False
    run([member("a", "ceph")], [DOM1])
    assert kinds(env) == ["freeze_guest:dom1", "ceph"]


def test_when_a_guest_cannot_be_paused_nothing_is_snapshotted_and_the_paused_ones_resume(env):
    env.answers["freeze_guest"] = [{"paused": True}, {"error": "libvirt is down"}]
    run([member("a", "lvm", host="st1"), member("b", "ceph")], [DOM1, DOM2])
    assert kinds(env) == ["freeze_guest:dom1", "freeze_guest:dom2", "thaw_guest:dom1"]
    assert {sid: s for sid, (s, _) in env.done.items()} == {"a": "error", "b": "error"}
    assert "libvirt is down" in env.done["a"][1]


def test_a_failed_snapshot_stops_the_others_and_the_guests_still_resume(env):
    env.answers["take_snapshot"] = [{"error": "VG full"}]
    run([member("a", "ceph"), member("b", "lvm", host="st2"), member("c", "ceph")], [DOM1])
    assert kinds(env) == ["freeze_guest:dom1", "ceph", "take_snapshot:b", "thaw_guest:dom1"]
    assert env.done["a"][0] == "available"
    assert env.done["b"] == ("error", "VG full")
    assert env.done["c"][0] == "error" and "VG full" in env.done["c"][1]


def test_the_nfs_disks_of_a_guest_are_copied_by_one_job_that_begins_while_it_is_paused(env):
    run([member("a", "nfs", server=DOM1), member("b", "nfs", server=DOM1), member("c", "lvm", host="st1")], [DOM1])
    order = kinds(env)
    assert order[:4] == ["freeze_guest:dom1", "lvm", f"start_disk_backup:dom1", order[3]]
    assert order[3].startswith("disk_backup_status") and order[4] == "thaw_guest:dom1"   # resumed once the job has begun
    start = next(e for e in env.events if e[0] == "start_disk_backup")
    assert start[1] == w.host_queue("compute", "comp01")
    assert env.done["a"] == ("available", w.nfs.snapshot_path(w._snap_lv_name("a")))
    assert env.done["b"] == ("available", w.nfs.snapshot_path(w._snap_lv_name("b")))
    assert order.count("start_disk_backup:dom1") == 1


def test_the_disk_job_gets_both_disks(env, monkeypatch):
    seen = []
    real = w._rpc.call
    monkeypatch.setattr(w._rpc, "call", lambda q, m, a, timeout=30: (seen.append(a) if m == "start_disk_backup" else None) or real(q, m, a, timeout))
    run([member("a", "nfs", server=DOM1), member("b", "nfs", server=DOM1)], [DOM1])
    [args] = seen
    assert args["libvirt_domain_name"] == "dom1"
    assert [(d["target_dev"], d["path"]) for d in args["disks"]] == [
        ("sda", w.nfs.snapshot_path(w._snap_lv_name("a"))), ("sdb", w.nfs.snapshot_path(w._snap_lv_name("b")))]


def test_an_nfs_volume_no_guest_uses_is_copied_after_the_guests_resume(env):
    run([member("a", "nfs"), member("b", "ceph")], [DOM1])
    assert kinds(env) == ["freeze_guest:dom1", "ceph", "thaw_guest:dom1", "nfs-copy"]
    assert env.done["a"] == ("available", f"/nfs/{w._snap_lv_name('a')}.qcow2")


def test_a_guest_that_turns_out_not_to_run_has_its_nfs_file_copied_after_the_resume(env):
    env.answers["start_disk_backup"] = [{"state": "not-running"}]
    run([member("a", "nfs", server=DOM1)], [DOM1])
    assert kinds(env) == ["freeze_guest:dom1", "start_disk_backup:dom1", "thaw_guest:dom1", "nfs-copy"]
    assert env.done["a"][0] == "available"


def test_a_disk_job_that_fails_puts_its_snapshots_in_error(env):
    env.answers["disk_backup_status"] = [{"state": "running", "begun": True}, {"state": "failed", "reason": "no space"}]
    run([member("a", "nfs", server=DOM1)], [DOM1])
    assert env.done["a"][0] == "error" and "no space" in env.done["a"][1]
    assert "thaw_guest:dom1" in kinds(env)


def test_a_resume_that_fails_does_not_fail_the_snapshots(env):
    env.answers["thaw_guest"] = [TimeoutError("no answer"), {"resumed": True}]
    run([member("a", "ceph")], [DOM1, DOM2])
    assert kinds(env)[-2:] == ["thaw_guest:dom1", "thaw_guest:dom2"]
    assert env.done["a"][0] == "available"


def test_take_snapshot_answers_with_the_path_and_the_old_cg_handler_is_gone(env):
    assert w.handle_take_snapshot(member("a", "lvm", host="st1")) == {"path": "/dev/vg/" + w._snap_lv_name("a")}
    assert w.HANDLERS["take_snapshot"] is w.handle_take_snapshot
    assert w.HANDLERS["create_group_snapshot"] is w.handle_create_group_snapshot
    assert "create_cgsnapshot" not in w.HANDLERS


def test_the_guests_wait_for_a_disk_copy_to_begin_in_short_steps(env, monkeypatch):
    slept = []
    monkeypatch.setattr(w, "NFS_BACKUP_POLL", 5)
    monkeypatch.setattr(w.time, "sleep", slept.append)
    env.answers["disk_backup_status"] = [{"state": "running", "begun": False}, {"state": "running", "begun": True}, {"state": "done"}]
    run([member("a", "nfs", server=DOM1)], [DOM1])
    assert slept[:2] == [w.GROUP_BEGIN_POLL, w.GROUP_BEGIN_POLL] and w.GROUP_BEGIN_POLL <= 0.5   # paused: every second counts
    assert env.done["a"][0] == "available"
