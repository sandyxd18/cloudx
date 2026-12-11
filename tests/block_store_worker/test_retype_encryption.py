"""Retype that encrypts or decrypts a detached volume: the worker copies it into a new volume through the LUKS layer on one
side, swaps the names (the old one is kept until the new one has the usual name) and reports to block-store."""
import json
import types

import pytest
from services.block_store_worker.app import luks, retype
from shared import key_client

GIB = 1024 ** 3
PASS = "c2VjcmV0LXBhc3NwaHJhc2UtMzItYnl0ZXMhIQ=="
LV = "vol-abc"
SW = types.SimpleNamespace()   # switches the tests flip: a copy that fails, a rename that fails, the base of a clone


@pytest.fixture
def env(monkeypatch, tmp_path):
    calls, names, reports = [], {LV}, []
    monkeypatch.setattr(key_client, "fetch_passphrase", lambda key_id: PASS)

    def run(argv, **kw):
        calls.append(("run", argv))
        if argv[1] == "info":
            return type("R", (), {"stdout": json.dumps({"virtual-size": 5 * GIB})})()
        if argv[1] == "convert" and SW.fail_copy:
            raise RuntimeError("qemu-img convert failed")

    def rename(old, new):
        if SW.fail_rename == new:
            SW.fail_rename = None   # once: putting the old volume back works
            raise RuntimeError(f"cannot rename to {new}")
        names.discard(old)
        names.add(new)
        calls.append(("rename", old, new))

    def make(name, *a, **k):
        names.add(name)
        calls.append(("create", name, *a))

    def drop(name, *a):
        names.discard(name)
        calls.append(("delete", name))

    for mod in (retype, luks):
        monkeypatch.setattr(mod, "run", run)
    monkeypatch.setattr(retype.lvm, "create", lambda name, gb, lvm_type="default": make(name, gb, lvm_type) or f"/dev/vg/{name}")
    monkeypatch.setattr(retype.lvm, "size_bytes", lambda path: 5 * GIB)
    monkeypatch.setattr(retype.lvm, "grow", lambda name, size: calls.append(("grow", name, size)))
    monkeypatch.setattr(retype.lvm, "delete", drop)
    monkeypatch.setattr(retype.lvm, "rename", rename)
    monkeypatch.setattr(retype.lvm, "exists", lambda name: name in names)
    monkeypatch.setattr(retype.lvm, "vg_name", lambda: "vg")
    monkeypatch.setattr(retype.ceph, "create", lambda name, gb: make(name, gb) or f"rbd:volumes/{name}")
    monkeypatch.setattr(retype.ceph, "delete", drop)
    monkeypatch.setattr(retype.ceph, "rename", rename)
    monkeypatch.setattr(retype.ceph, "exists", lambda name: name in names)
    monkeypatch.setattr(retype.ceph, "CEPH_POOL", "volumes")
    monkeypatch.setattr(retype.ceph, "CEPH_USER", "cloudx")
    monkeypatch.setattr(retype.ceph, "CEPH_KEYRING", "")
    monkeypatch.setattr(retype.ceph, "CEPH_CONF", "/etc/ceph/ceph.conf")
    monkeypatch.setattr(retype.ceph, "set_qos", lambda name, **k: calls.append(("qos", name, k)))
    monkeypatch.setattr(retype.nfs, "_vol_path", lambda name: tmp_path / f"{name}.qcow2")
    monkeypatch.setattr(retype.nfs, "create", lambda name, gb, **k: make(name, gb) or str(tmp_path / f"{name}.qcow2"))
    monkeypatch.setattr(retype.nfs, "delete", drop)
    monkeypatch.setattr(retype, "_rename_file", rename)
    monkeypatch.setattr(retype, "_file_exists", lambda name: name in names)
    monkeypatch.setattr(luks, "create_exact", lambda backend, name, gb, size, key: make(name, gb, size, key) or
                        {"lvm": f"/dev/vg/{name}", "ceph": f"rbd:volumes/{name}", "nfs": str(tmp_path / f"{name}.qcow2")}[backend])
    monkeypatch.setattr(retype.images, "base_parent", lambda lv: SW.parent)
    monkeypatch.setattr(retype.images, "release_base", lambda name, url: calls.append(("release_base", name)))
    monkeypatch.setattr(retype, "_image_api_url", lambda: "http://image:8002")
    monkeypatch.setattr(retype, "report", lambda volume_id, body: reports.append((volume_id, body)))
    SW.fail_copy, SW.fail_rename, SW.parent = False, None, None
    return calls, names, reports, tmp_path


def _args(backend, encrypt=True, **extra):
    path = {"lvm": f"/dev/vg/{LV}", "ceph": f"rbd:volumes/{LV}", "nfs": f"/mnt/{LV}.qcow2"}[backend]
    return {"volume_id": "abc", "backend": backend, "path": path, "size_gb": 5, "new_type": "secure", "lvm_type": "default",
            "old_key_id": None if encrypt else "old-key", "new_key_id": "new-key" if encrypt else None, **extra}


def _convert(calls):
    (argv,) = [c[1] for c in calls if c[0] == "run" and c[1][1] == "convert"]
    return argv


def _opts(argv, flag):
    return argv[argv.index(flag) + 1] if flag != "src" else argv[-2]


def test_encrypting_an_lvm_volume_copies_into_a_luks_container_and_takes_the_usual_name(env, monkeypatch):
    calls, names, reports, _ = env
    retype.handle_retype_volume({**_args("lvm"), "path": f"/dev/vg/{LV}"})
    assert ("create", f"{LV}-rt", 5, 5 * GIB, "new-key") in calls
    argv = _convert(calls)
    assert argv[:3] == ["qemu-img", "convert", "-n"] and PASS not in " ".join(argv)
    assert argv[-2] == f"driver=raw,file.driver=host_device,file.filename=/dev/vg/{LV}"
    assert argv[-1] == f"driver=luks,key-secret=k,file.driver=host_device,file.filename=/dev/vg/{LV}-rt"
    assert [c for c in calls if c[0] in ("rename", "delete")] == [
        ("rename", LV, f"{LV}-old"), ("rename", f"{LV}-rt", LV), ("delete", f"{LV}-old")]
    assert names == {LV}
    assert reports == [("abc", {"ok": True, "path": f"/dev/vg/{LV}", "new_type": "secure", "old_key_id": None,
                                   "new_key_id": "new-key"})]


def test_decrypting_a_ceph_volume_copies_out_of_the_luks_layer_into_a_plain_image(env):
    calls, names, reports, _ = env
    retype.handle_retype_volume(_args("ceph", encrypt=False, max_iops=100))
    assert ("create", f"{LV}-rt", 5) in calls and ("qos", f"{LV}-rt", {"max_iops": 100, "max_throughput_mbps": None}) in calls
    argv = _convert(calls)
    assert argv[-2] == f"driver=luks,key-secret=k,file.driver=rbd,file.filename=rbd:volumes/{LV}:id=cloudx:conf=/etc/ceph/ceph.conf"
    assert argv[-1] == f"driver=raw,file.driver=rbd,file.filename=rbd:volumes/{LV}-rt:id=cloudx:conf=/etc/ceph/ceph.conf"
    assert reports[0][1]["ok"] is True and reports[0][1]["path"] == f"rbd:volumes/{LV}" and reports[0][1]["new_key_id"] is None


def test_encrypting_an_nfs_volume_writes_a_qcow2_with_luks_inside(env):
    calls, names, reports, tmp = env
    retype.handle_retype_volume(_args("nfs"))
    argv = _convert(calls)
    assert argv[-2] == f"driver=qcow2,file.driver=file,file.filename={tmp}/{LV}.qcow2"
    assert argv[-1] == f"driver=qcow2,encrypt.key-secret=k,file.driver=file,file.filename={tmp}/{LV}-rt.qcow2"
    assert reports[0][1]["ok"] is True and reports[0][1]["path"] == f"{tmp}/{LV}.qcow2"


def test_the_base_of_a_ceph_clone_is_released_once_the_clone_is_gone(env):
    calls, names, reports, _ = env
    SW.parent = "img-1234"
    retype.handle_retype_volume(_args("ceph"))
    assert calls.index(("delete", f"{LV}-old")) < calls.index(("release_base", "img-1234"))


def test_a_failed_copy_removes_the_new_volume_and_keeps_the_old_one(env):
    calls, names, reports, _ = env
    SW.fail_copy = True
    retype.handle_retype_volume(_args("lvm"))
    assert names == {LV} and not [c for c in calls if c[0] == "rename"]
    assert reports[0][1]["ok"] is False and reports[0][1]["intact"] is True and "convert failed" in reports[0][1]["error"]
    assert reports[0][1]["new_key_id"] == "new-key"


def test_a_failed_swap_puts_the_old_volume_back(env):
    calls, names, reports, _ = env
    SW.fail_rename = LV   # the copy cannot take the usual name
    retype.handle_retype_volume(_args("ceph"))
    assert names == {LV} and ("rename", f"{LV}-old", LV) in calls
    assert reports[0][1]["ok"] is False and reports[0][1]["intact"] is True


def test_a_leftover_old_volume_stops_the_retype_before_anything_is_made(env):
    calls, names, reports, _ = env
    names.add(f"{LV}-old")
    retype.handle_retype_volume(_args("lvm"))
    assert not [c for c in calls if c[0] in ("create", "rename", "run")]
    assert reports[0][1]["ok"] is False and f"{LV}-old" in reports[0][1]["error"]


def test_a_stale_copy_from_an_earlier_attempt_is_removed_first(env):
    calls, names, reports, _ = env
    names.add(f"{LV}-rt")
    retype.handle_retype_volume(_args("ceph"))
    assert calls.index(("delete", f"{LV}-rt")) < calls.index(("create", f"{LV}-rt", 5, 5 * GIB, "new-key"))
    assert reports[0][1]["ok"] is True


def test_the_worker_takes_retype_messages():
    from services.block_store_worker.app import main as w
    assert w.HANDLERS["retype_volume"] is retype.handle_retype_volume
