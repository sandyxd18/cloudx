"""A copy that is asked to be larger than its source is larger. On Ceph and NFS it kept the size of the source, while the volume
was recorded, and counted in the quota, with the size that was asked for."""
import json
import shutil
import subprocess

import pytest

from services.block_store_worker.app import main as w

GB = 2 ** 30
FROM = [{"snapshot_id": "s1"}, {"source_volume_id": "v0"}]


@pytest.fixture
def done(monkeypatch):
    out = []
    monkeypatch.setattr(w, "conductor_update_volume", lambda vid, f: out.append(f))
    monkeypatch.setattr(w, "conductor_mark_volume_error", lambda vid, msg: out.append({"error": msg}))
    return out


@pytest.mark.parametrize("source", FROM)
@pytest.mark.parametrize("key", [None, "k1"])
@pytest.mark.parametrize("asked, grown", [(1, []), (3, [("vol-abc", 3)])])
def test_ceph(monkeypatch, done, source, key, asked, grown):
    seen = []
    monkeypatch.setattr(w.ceph, "clone", lambda *a: "rbd:volumes/vol-abc")
    monkeypatch.setattr(w.ceph, "copy", lambda *a: "rbd:volumes/vol-abc")
    monkeypatch.setattr(w.ceph, "size_bytes", lambda lv: GB)
    monkeypatch.setattr(w.ceph, "extend", lambda lv, gb: seen.append((lv, gb)))
    path = {"snapshot_path": "rbd:volumes/vol-src@snap"} if "snapshot_id" in source else {"source_path": "rbd:volumes/vol-src"}
    w.handle_create_volume({"volume_id": "abc", "size_gb": asked, "backend": "ceph", "encryption_key_id": key, **source, **path})
    assert seen == grown and done[-1]["status"] == "available"


@pytest.mark.skipif(not shutil.which("qemu-img"), reason="needs qemu-img")
@pytest.mark.parametrize("source", FROM)
@pytest.mark.parametrize("asked", [1, 3])
def test_nfs_with_real_files(monkeypatch, done, tmp_path, source, asked):
    monkeypatch.setattr(w.nfs, "_vol_path", lambda name: tmp_path / f"{name}.qcow2")
    src = tmp_path / "src.qcow2"
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", str(src), "1G"], check=True)
    w.handle_create_volume({"volume_id": "abc", "size_gb": asked, "backend": "nfs", **source, "snapshot_path" if "snapshot_id" in source else "source_path": str(src)})
    made = json.loads(subprocess.run(["qemu-img", "info", "--output=json", done[-1]["path"]], check=True, capture_output=True).stdout)
    assert made["virtual-size"] == asked * GB


def test_nfs_encrypted_grows_with_its_key(monkeypatch, done, tmp_path):
    seen = []
    monkeypatch.setattr(w.nfs, "clone", lambda *a, **k: "/mnt/vol-abc.qcow2")
    monkeypatch.setattr(w.nfs, "size_bytes", lambda lv: GB)
    monkeypatch.setattr(w.luks, "extend", lambda *a: seen.append(a))
    w.handle_create_volume({"volume_id": "abc", "size_gb": 3, "backend": "nfs", "encryption_key_id": "k1", "source_volume_id": "v0", "source_path": "/mnt/src.qcow2"})
    assert seen == [("nfs", "vol-abc", 3, "k1")] and done[-1]["status"] == "available"


def test_the_size_of_an_rbd_image(monkeypatch):
    asked = []
    monkeypatch.setattr(w.ceph, "pool", lambda: "volumes")
    monkeypatch.setattr(w.ceph, "_rbd", lambda *a, **k: asked.append(a) or '{"name": "vol-abc", "size": 2147483648}')
    assert w.ceph.size_bytes("vol-abc") == 2 * GB
    assert asked == [("info", "volumes/vol-abc", "--format", "json")]
