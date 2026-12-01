"""Formatting an encrypted volume: the passphrase is read from key-manager into a 0600 tmpfs file, handed to qemu-img by file
(never by value), and the file is gone afterwards. A failure removes the half-made volume."""
import os
import stat

import pytest
import requests
from services.block_store_worker.app import luks
from services.block_store_worker.app import main as w
from shared import catalog, key_client

GIB = 1024 ** 3
PASS = "c2VjcmV0LXBhc3NwaHJhc2UtMzItYnl0ZXMhIQ=="


@pytest.fixture
def key(monkeypatch):
    seen = {"files": []}
    monkeypatch.setattr(key_client, "fetch_passphrase", lambda key_id: seen.setdefault("key_id", key_id) and PASS)
    return seen


def test_the_passphrase_file_is_private_holds_the_key_and_is_removed(key):
    with key_client.passphrase_file("sec-1") as path:
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert open(path).read() == PASS
    assert not os.path.exists(path) and key["key_id"] == "sec-1"


def test_the_passphrase_file_is_removed_when_the_block_fails(key):
    with pytest.raises(ValueError):
        with key_client.passphrase_file("sec-1") as path:
            raise ValueError("boom")
    assert not os.path.exists(path)


def test_fetch_uses_the_internal_token_and_never_echoes_the_answer(monkeypatch):
    monkeypatch.setenv("INTERNAL_TOKEN", "tok")
    monkeypatch.setattr(catalog, "url", lambda service: "http://km.test/")
    asked = {}

    class Reply:
        status_code = 500
        text = PASS

        def json(self):
            return {"payload": PASS}

    monkeypatch.setattr(requests, "get", lambda url, **kw: asked.update(url=url, headers=kw["headers"]) or Reply())
    with pytest.raises(RuntimeError) as e:
        key_client.fetch_passphrase("sec-9")
    assert asked == {"url": "http://km.test/internal/secrets/sec-9", "headers": {"X-Internal-Token": "tok"}}
    assert PASS not in str(e.value) and "sec-9" in str(e.value)


@pytest.mark.parametrize("kind, fmt", [
    ("luks", ["-f", "luks", "-o", "key-secret=k"]),
    ("qcow2", ["-f", "qcow2", "-o", "encrypt.format=luks,encrypt.key-secret=k"]),
])
def test_create_args_pass_the_key_by_file(kind, fmt):
    args = luks.create_args(kind, "/dev/vg/lv", 5 * GIB, "/dev/shm/.luks-x")
    assert args == ["qemu-img", "create", "--object", "secret,id=k,file=/dev/shm/.luks-x", *fmt, "/dev/vg/lv", str(5 * GIB)]
    assert PASS not in " ".join(args)


@pytest.fixture
def worker(monkeypatch, key):
    calls = []
    monkeypatch.setattr(luks, "run", lambda argv, **kw: calls.append(("qemu-img", argv)))
    monkeypatch.setattr(w.lvm, "create", lambda lv, gb, lvm_type="default": calls.append(("lvm.create", lv, gb)) or f"/dev/vg/{lv}")
    monkeypatch.setattr(w.lvm, "delete", lambda lv: calls.append(("lvm.delete", lv)))
    monkeypatch.setattr(w.ceph, "delete", lambda lv: calls.append(("ceph.delete", lv)))
    monkeypatch.setattr(w.ceph, "_rbd", lambda *a, **k: calls.append(("rbd", a)) or "")
    monkeypatch.setattr(w.nfs, "_vol_path", lambda name: __import__("pathlib").Path(f"/mnt/{name}.qcow2"))
    monkeypatch.setattr(w, "conductor_update_volume", lambda vid, f: calls.append(("update", f["status"], f.get("path"))))
    monkeypatch.setattr(w, "conductor_mark_volume_error", lambda vid, msg: calls.append(("error", msg)))
    return calls


def _args(backend, **extra):
    return {"volume_id": "abc", "size_gb": 5, "backend": backend, "encryption_key_id": "sec-1", **extra}


def test_blank_encrypted_lvm_volume_is_formatted_smaller_than_the_lv_by_the_header(worker):
    w.handle_create_volume(_args("lvm"))
    argv = next(c[1] for c in worker if c[0] == "qemu-img")
    assert argv[argv.index("-f") + 1] == "luks" and argv[-2] == "/dev/vg/vol-abc"
    assert int(argv[-1]) == 5 * GIB - luks.LUKS_OVERHEAD
    assert worker[-1] == ("update", "available", "/dev/vg/vol-abc")


def test_blank_encrypted_ceph_volume_is_made_by_qemu_img_not_rbd_create(worker):
    w.handle_create_volume(_args("ceph"))
    argv = next(c[1] for c in worker if c[0] == "qemu-img")
    assert argv[argv.index("-f") + 1] == "luks" and argv[-2].startswith("rbd:") and argv[-2].count("vol-abc") == 1
    assert int(argv[-1]) == 5 * GIB
    assert not [c for c in worker if c[0] == "rbd"]
    assert worker[-1][0:2] == ("update", "available") and worker[-1][2].startswith("rbd:")


def test_blank_encrypted_nfs_volume_is_a_qcow2_with_luks_inside(worker):
    w.handle_create_volume(_args("nfs"))
    argv = next(c[1] for c in worker if c[0] == "qemu-img")
    assert argv[argv.index("-f") + 1] == "qcow2" and "encrypt.format=luks,encrypt.key-secret=k" in argv
    assert argv[-2] == "/mnt/vol-abc.qcow2" and argv[-1] == str(5 * GIB)
    assert worker[-1] == ("update", "available", "/mnt/vol-abc.qcow2")


def test_a_failed_format_removes_the_volume_and_marks_the_error(worker, monkeypatch):
    def boom(argv, **kw):
        raise RuntimeError("qemu-img failed")

    monkeypatch.setattr(luks, "run", boom)
    w.handle_create_volume(_args("lvm"))
    assert ("lvm.delete", "vol-abc") in worker
    assert worker[-1][0] == "error" and not [c for c in worker if c[0] == "update"]


def test_a_plain_volume_never_reads_a_key(worker, monkeypatch):
    monkeypatch.setattr(key_client, "fetch_passphrase", lambda key_id: pytest.fail("a plain volume read a key"))
    w.handle_create_volume({"volume_id": "abc", "size_gb": 5, "backend": "lvm"})
    assert ("lvm.create", "vol-abc", 5) in worker and not [c for c in worker if c[0] == "qemu-img"]


def test_an_encrypted_image_volume_is_refused(worker):
    w.handle_create_volume(_args("lvm", image_ref="img"))
    assert worker[-1][0] == "error" and "encrypted" in worker[-1][1]


def test_nfs_clone_and_snapshot_of_an_encrypted_volume_copy_the_file(worker, monkeypatch):
    seen = []
    monkeypatch.setattr(w.nfs, "clone", lambda *a, **k: seen.append(("clone", k)) or "/mnt/vol-abc.qcow2")
    monkeypatch.setattr(w.nfs, "snapshot", lambda *a, **k: seen.append(("snapshot", k)) or "/mnt/snap.qcow2")
    monkeypatch.setattr(w, "conductor_update_snapshot", lambda sid, fields: None)
    monkeypatch.setattr(w, "conductor_mark_snapshot_error", lambda sid, msg: seen.append(("snapshot-error", msg)))
    w.handle_create_volume(_args("nfs", snapshot_id="s1", snapshot_path="/mnt/snap.qcow2"))
    w.handle_create_snapshot({"snapshot_id": "s2", "volume_path": "/mnt/vol-x.qcow2", "backend": "nfs", "encrypted": True})
    assert seen == [("clone", {"encrypted": True}), ("snapshot", {"full_copy": True})]


# ── extend ──────────────────────────────────────────────────────────────────────

@pytest.fixture
def extending(worker, monkeypatch):
    monkeypatch.setattr(w.lvm, "extend", lambda lv, gb, resize_fs=True: worker.append(("lvm.extend", lv, gb, resize_fs)))
    monkeypatch.setattr(w.ceph, "extend", lambda lv, gb: worker.append(("ceph.extend", lv, gb)))
    monkeypatch.setattr(w.nfs, "extend", lambda lv, gb: worker.append(("nfs.extend", lv, gb)))
    monkeypatch.setattr(w, "conductor_update_volume", lambda vid, f: worker.append(("update", f["status"], f.get("size_gb"))))
    return worker


def _extend(backend, **extra):
    return {"volume_id": "abc", "backend": backend, "new_size_gb": 8, **extra}


def test_extending_an_encrypted_lvm_volume_grows_the_lv_and_leaves_the_container_alone(extending):
    w.handle_extend_volume(_extend("lvm", encryption_key_id="sec-1"))
    assert ("lvm.extend", "vol-abc", 8, False) in extending      # no growpart/resize2fs on a LUKS container
    assert extending[-1] == ("update", "available", 8)
    assert not [c for c in extending if c[0] == "qemu-img"]


def test_extending_a_plain_lvm_volume_still_resizes_its_filesystem(extending):
    w.handle_extend_volume(_extend("lvm"))
    assert ("lvm.extend", "vol-abc", 8, True) in extending


def test_extending_an_encrypted_ceph_volume_resizes_the_image(extending):
    w.handle_extend_volume(_extend("ceph", encryption_key_id="sec-1"))
    assert ("ceph.extend", "vol-abc", 8) in extending and extending[-1] == ("update", "available", 8)


def test_extending_an_encrypted_nfs_volume_gives_qemu_img_the_key_by_file(extending, key):
    w.handle_extend_volume(_extend("nfs", encryption_key_id="sec-1"))
    argv = next(c[1] for c in extending if c[0] == "qemu-img")
    assert argv[:2] == ["qemu-img", "resize"] and "--image-opts" in argv
    assert any(a.startswith("secret,id=k,file=") for a in argv) and PASS not in " ".join(argv)
    assert "driver=qcow2,encrypt.key-secret=k,file.driver=file,file.filename=/mnt/vol-abc.qcow2" in argv
    assert argv[-1] == str(8 * GIB)
    assert not [c for c in extending if c[0] == "nfs.extend"]    # the plain resize cannot open the file
    assert key["key_id"] == "sec-1" and extending[-1] == ("update", "available", 8)


def test_a_failed_encrypted_extend_marks_the_volume_in_error(extending, monkeypatch):
    def boom(argv, **kw):
        raise RuntimeError("qemu-img failed")

    monkeypatch.setattr(luks, "run", boom)
    w.handle_extend_volume(_extend("nfs", encryption_key_id="sec-1"))
    assert extending[-1][0] == "error" and "qemu-img failed" in extending[-1][1]


# ── backup and restore ──────────────────────────────────────────────────────────

def test_a_backup_of_an_encrypted_volume_is_an_export_of_the_container_and_reads_no_key(monkeypatch, key):
    seen = []
    monkeypatch.setattr(key_client, "fetch_passphrase", lambda key_id: pytest.fail("a backup must not read the key"))
    monkeypatch.setattr(w, "_mc_alias", lambda: None)
    monkeypatch.setattr(w, "_mc", lambda *a, **k: seen.append("upload"))
    monkeypatch.setattr(w, "conductor_update_backup", lambda *a: seen.append("ok"))
    monkeypatch.setattr(w, "conductor_mark_backup_error", lambda *a: seen.append("err"))
    monkeypatch.setattr(w.lvm, "snapshot", lambda lv, snap, gb: f"/dev/vg/{snap}")
    monkeypatch.setattr(w.lvm, "delete", lambda name: None)
    monkeypatch.setattr(w, "_export_volume_to_file", lambda path, backend, dest: seen.append(("export", backend)))
    w.handle_backup_volume({"backup_id": "bk", "volume_path": "/dev/vg/vol-abc", "backend": "lvm", "size_gb": 5, "object_key": "k"})
    assert seen == [("export", "lvm"), "upload", "ok"]


def test_restoring_an_encrypted_ceph_backup_does_not_shrink_the_image(monkeypatch, key):
    """qemu-img makes the RBD image of an encrypted volume `size + LUKS header` big: shrinking it to size_gb would cut the end of
    the container (and the guest's last sectors)."""
    seen = []
    monkeypatch.setattr(w, "_mc_alias", lambda: None)
    monkeypatch.setattr(w, "_mc", lambda *a, **k: None)
    monkeypatch.setattr(w.ceph, "_rbd", lambda *a, **k: seen.append(("rbd", a)) or "")
    monkeypatch.setattr(w.ceph, "run", lambda argv, **k: seen.append(("run", argv)))
    monkeypatch.setattr(w, "conductor_update_volume", lambda vid, f: seen.append(("update", f["status"])))
    monkeypatch.setattr(w, "conductor_mark_volume_error", lambda vid, msg: seen.append(("error", msg)))
    base = {"backup_id": "bk", "object_key": "k", "volume_id": "abc", "backend": "ceph", "size_gb": 5}

    w.handle_restore_backup({**base, "encrypted": True})
    assert not [c for c in seen if c[0] == "rbd"] and seen[-1] == ("update", "available")

    seen.clear()
    w.handle_restore_backup(base)   # a plain volume is still resized to the size asked for
    assert [c for c in seen if c[0] == "rbd" and "resize" in c[1]]
