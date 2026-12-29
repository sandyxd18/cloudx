"""The backup of an NFS volume is a qcow2 file that holds one moment, and restores into an NFS volume (it went to an LV)."""
import shutil
import subprocess

import pytest

from services.block_store_worker.app import main as w

needs_qemu = pytest.mark.skipif(not shutil.which("qemu-img") or not shutil.which("qemu-io"), reason="qemu-img/qemu-io not installed")


@pytest.fixture
def env(monkeypatch, tmp_path):
    """A NFS share and a bucket on disk; `seen` holds what the conductor was told."""
    share, bucket, seen = tmp_path / "share", tmp_path / "bucket", []
    share.mkdir()
    bucket.mkdir()

    def mc(args, **k):
        side = lambda p: bucket / p.split("/")[-1] if p.startswith("cloudx/") else p  # noqa: E731
        shutil.copyfile(side(args[1]), side(args[2]))
    monkeypatch.setattr(w.nfs, "STORAGE_NFS_DIR", str(share))
    monkeypatch.setattr(w, "_mc_alias", lambda: None)
    monkeypatch.setattr(w, "_mc", mc)
    monkeypatch.setattr(w, "conductor_update_backup", lambda bid, f: seen.append(("backup", f["status"])))
    monkeypatch.setattr(w, "conductor_mark_backup_error", lambda bid, msg: seen.append(("backup", "error", msg)))
    monkeypatch.setattr(w, "conductor_update_volume", lambda vid, f: seen.append(("volume", f["status"], f["path"])))
    monkeypatch.setattr(w, "conductor_mark_volume_error", lambda vid, msg: seen.append(("volume", "error", msg)))
    monkeypatch.setattr(w.lvm, "create", lambda *a, **k: pytest.fail("an NFS volume went to LVM"))
    return share, bucket, seen


def backup(share, **kw):
    w.handle_backup_volume({"backup_id": "bk-1", "volume_id": "v1", "volume_path": str(share / "vol-abc.qcow2"), "backend": "nfs",
                            "size_gb": 1, "object_key": "volumes/p/bk-1.qcow2", **kw})


def restore():
    w.handle_restore_backup({"backup_id": "bk-1", "object_key": "volumes/p/bk-1.qcow2", "volume_id": "v2", "backend": "nfs", "size_gb": 1})


def qemu(*cmd):
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


@needs_qemu
def test_a_restored_backup_holds_the_data_of_the_moment_it_was_taken(env):
    share, _, seen = env
    vol = str(share / "vol-abc.qcow2")
    qemu("qemu-img", "create", "-q", "-f", "qcow2", vol, "1G")
    qemu("qemu-io", "-f", "qcow2", "-c", "write -P 0x11 0 1M", vol)
    backup(share)
    qemu("qemu-io", "-f", "qcow2", "-c", "write -P 0x22 0 1M", vol)
    restore()
    assert [s[:2] for s in seen] == [("backup", "available"), ("volume", "available")], seen
    path = seen[1][2]
    assert path == w.nfs.snapshot_path(w._lv_name("v2"))
    assert "verification failed" not in qemu("qemu-io", "-r", "-f", "qcow2", "-c", "read -P 0x11 0 1M", path)
    assert '"virtual-size": 1073741824' in qemu("qemu-img", "info", "--output=json", path)
    assert sorted(p.name for p in share.iterdir()) == sorted(["vol-abc.qcow2", path.split("/")[-1]])   # no snapshot left


@needs_qemu
@pytest.mark.parametrize("link", [["-b", "secret.raw", "-F", "raw"], ["-o", "data_file=secret.raw"]])
def test_a_backup_that_points_at_another_file_is_not_restored(env, link, monkeypatch):
    share, bucket, seen = env
    monkeypatch.chdir(bucket)   # qemu-img makes the data file where it runs
    (bucket / "secret.raw").write_bytes(b"s" * 1048576)
    qemu("qemu-img", "create", "-q", "-f", "qcow2", *link, str(bucket / "bk-1.qcow2"), "1M")
    restore()
    assert seen[0][:2] == ("volume", "error") and "another file" in seen[0][2] and not list(share.iterdir())


def test_the_disk_of_a_running_guest_is_copied_by_its_node(env, monkeypatch):
    share, bucket, seen = env
    calls = []

    def call(queue, method, args, timeout=30):
        calls.append(method)
        with open(args["path"], "w") as f:
            f.write("copy")
        return {"state": "done"}
    monkeypatch.setattr(w._rpc, "call", call)
    backup(share, server={"host": "comp01", "libvirt_domain_name": "dom", "target_dev": "sdb"})
    assert calls == ["start_disk_backup"] and seen == [("backup", "available")]
    assert (bucket / "bk-1.qcow2").read_text() == "copy" and not list(share.iterdir())


def test_a_failed_copy_leaves_no_file_and_no_available_backup(env, monkeypatch):
    share, _, seen = env

    def call(queue, method, args, timeout=30):
        with open(args["path"], "w") as f:
            f.write("half")
        return {"state": "failed", "reason": "no space"}
    monkeypatch.setattr(w._rpc, "call", call)
    backup(share, server={"host": "comp01", "libvirt_domain_name": "dom", "target_dev": "sdb"})
    assert seen[0][:2] == ("backup", "error") and "no space" in seen[0][2] and not list(share.iterdir())


def _opts(path, secret):
    return ["--object", f"secret,id=k,file={secret}", "--image-opts",
            f"driver=qcow2,encrypt.key-secret=k,file.driver=file,file.filename={path}"]


@needs_qemu
def test_an_encrypted_volume_is_backed_up_and_restored_as_it_is_without_its_key(env, tmp_path, monkeypatch):
    share, bucket, seen = env
    monkeypatch.setattr(__import__("shared.key_client").key_client, "fetch_passphrase", lambda key_id: pytest.fail("a backup or restore read the key"))
    secret = tmp_path / "pass"
    secret.write_text("a-test-passphrase")
    vol = str(share / "vol-abc.qcow2")
    qemu("qemu-img", "create", "-q", "--object", f"secret,id=k,file={secret}", "-f", "qcow2",
         "-o", "encrypt.format=luks,encrypt.key-secret=k", vol, "1G")
    qemu("qemu-io", *_opts(vol, secret), "-c", "write -P 0x33 0 1M")
    backup(share)
    assert b"\x33" * 4096 not in (bucket / "bk-1.qcow2").read_bytes()   # what leaves the node is encrypted
    w.handle_restore_backup({"backup_id": "bk-1", "object_key": "volumes/p/bk-1.qcow2", "volume_id": "v2", "backend": "nfs",
                             "size_gb": 1, "encrypted": True})
    assert [s[:2] for s in seen] == [("backup", "available"), ("volume", "available")], seen
    assert "verification failed" not in qemu("qemu-io", "-r", *_opts(seen[1][2], secret), "-c", "read -P 0x33 0 1M")


@needs_qemu
def test_an_encrypted_backup_that_points_at_another_file_is_not_restored(env, tmp_path):
    share, bucket, seen = env
    (bucket / "base.raw").write_bytes(b"s" * 1048576)
    qemu("qemu-img", "create", "-q", "-f", "qcow2", "-b", str(bucket / "base.raw"), "-F", "raw", str(bucket / "bk-1.qcow2"), "1M")
    w.handle_restore_backup({"backup_id": "bk-1", "object_key": "volumes/p/bk-1.qcow2", "volume_id": "v2", "backend": "nfs",
                             "size_gb": 1, "encrypted": True})
    assert seen[0][:2] == ("volume", "error") and "another file" in seen[0][2] and not list(share.iterdir())
