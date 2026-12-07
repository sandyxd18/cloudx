"""An NFS snapshot is a copy of its own. It was an overlay on the volume's file, so it changed with every later write."""
import shutil
import subprocess

import pytest

from services.block_store_worker.app import main as w

SERVER = {"host": "comp01", "libvirt_domain_name": "dom", "target_dev": "sdb"}


@pytest.fixture
def seen(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(w.nfs, "STORAGE_NFS_DIR", str(tmp_path))
    monkeypatch.setattr(w.nfs, "run", lambda cmd, **k: calls.append(cmd))
    monkeypatch.setattr(w, "NFS_BACKUP_POLL", 0)
    monkeypatch.setattr(w, "conductor_update_snapshot", lambda sid, f: calls.append(("update", f["status"], f["path"])))
    monkeypatch.setattr(w, "conductor_mark_snapshot_error", lambda sid, msg: calls.append(("error", msg)))
    (tmp_path / "vol-abc.qcow2").write_text("x")
    return calls


def snapshot(tmp_path, **kw):
    w.handle_create_snapshot({"snapshot_id": "s-1", "volume_path": str(tmp_path / "vol-abc.qcow2"), "backend": "nfs", **kw})


def rpc(monkeypatch, *states):
    calls, left = [], list(states)

    def call(queue, method, args, timeout=30):
        calls.append((queue, method, args))
        return left.pop(0)
    monkeypatch.setattr(w._rpc, "call", call)
    return calls


def test_a_volume_not_in_use_is_copied_byte_for_byte_under_qemus_file_lock(seen, tmp_path):
    snapshot(tmp_path)
    cmd = seen[0]
    assert cmd[:2] == ["qemu-img", "convert"] and "-b" not in cmd and "-U" not in cmd
    assert cmd[2:6] == ["-f", "raw", "-O", "raw"] and cmd[6] == str(tmp_path / "vol-abc.qcow2")
    assert seen[1][:2] == ("update", "available")


def test_the_disk_of_a_running_guest_is_copied_by_its_compute_node(seen, tmp_path, monkeypatch):
    calls = rpc(monkeypatch, {"state": "running"}, {"state": "running"}, {"state": "done"})
    snapshot(tmp_path, server=SERVER)
    assert [c[1] for c in calls] == ["start_disk_backup", "disk_backup_status", "disk_backup_status"]
    assert calls[0][0] == w.host_queue("compute", "comp01")
    assert calls[0][2]["libvirt_domain_name"] == "dom" and calls[0][2]["target_dev"] == "sdb"
    path = calls[0][2]["path"]
    assert path.startswith(str(tmp_path)) and path.endswith(".qcow2") and not path.endswith("vol-abc.qcow2")
    assert seen == [("update", "available", path)]


def test_the_file_is_copied_when_the_guest_turns_out_not_to_run(seen, tmp_path, monkeypatch):
    rpc(monkeypatch, {"state": "not-running"})
    snapshot(tmp_path, server=SERVER)
    assert seen[0][:2] == ["qemu-img", "convert"] and seen[1][1] == "available"


@pytest.mark.parametrize("state", [{"state": "failed", "reason": "no space"}, {"state": "unknown"}])
def test_a_copy_that_failed_or_was_lost_puts_the_snapshot_in_error(seen, tmp_path, monkeypatch, state):
    rpc(monkeypatch, {"state": "running"}, state)
    snapshot(tmp_path, server=SERVER)
    assert [c[0] for c in seen] == ["error"]


def test_one_unanswered_question_does_not_fail_the_copy(seen, tmp_path, monkeypatch):
    answers = [{"state": "running"}, TimeoutError("no answer"), {"state": "done"}]

    def call(*a, **k):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer
    monkeypatch.setattr(w._rpc, "call", call)
    snapshot(tmp_path, server=SERVER)
    assert seen[-1][1] == "available"


def test_a_group_snapshot_copies_the_disk_of_a_running_guest_the_same_way(seen, tmp_path, monkeypatch):
    calls = rpc(monkeypatch, {"state": "running"}, {"state": "done"})
    monkeypatch.setattr(w._rpc, "cast", lambda svc, op, args: seen.append((op, args.get("status"))))
    w.handle_create_cgsnapshot({"cgsnapshot_id": "cg-12345678", "volumes": [{
        "volume_id": "v-aaaaaaaa", "name": "v", "backend": "nfs", "size_gb": 1, "path": str(tmp_path / "vol-abc.qcow2"), "server": SERVER}]})
    assert calls[0][1] == "start_disk_backup" and ("create_snapshot_record", "available") in seen


def test_an_image_made_of_an_nfs_snapshot_is_read_as_qcow2(monkeypatch):
    cmds = []
    monkeypatch.setattr(w, "run", lambda cmd, **k: cmds.append(cmd))
    monkeypatch.setattr(w, "_image_api_url", lambda args: "http://image")
    monkeypatch.setattr(w, "internal_headers", dict)
    monkeypatch.setattr(w.requests, "post", lambda *a, **k: type("R", (), {"status_code": 201, "text": ""})())
    w._upload_snapshot_as_image("/nfs/snap-1.qcow2", "nfs", {"name": "i", "project_id": "p"}, {})
    [cmd] = cmds
    assert cmd[:7] == ["qemu-img", "convert", "-f", "qcow2", "-O", "qcow2", "/nfs/snap-1.qcow2"]


@pytest.mark.skipif(not shutil.which("qemu-io"), reason="needs qemu-utils")
def test_a_later_write_to_the_volume_is_not_in_the_snapshot(monkeypatch, tmp_path):
    monkeypatch.setattr(w.nfs, "STORAGE_NFS_DIR", str(tmp_path))
    vol = w.nfs.create("vol-x", 1)
    io = lambda f, c: subprocess.run(["qemu-io", "-f", "qcow2", "-c", c, f], capture_output=True, text=True).stdout  # noqa: E731
    io(vol, "write -P 0x11 0 64k")
    snap = w.nfs.snapshot("vol-x", "snap-x")
    io(vol, "write -P 0x22 0 64k")
    assert "failed" not in io(snap, "read -P 0x11 0 64k")
