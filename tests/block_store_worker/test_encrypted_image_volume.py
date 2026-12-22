"""An encrypted volume from an image: the worker makes the LUKS container first and has qemu-img write the image into it
through the LUKS layer (the key by file, never by value). No clone of a Ceph base: the bytes differ per key."""
import contextlib
import json

import pytest
from services.block_store_worker.app import images, luks
from services.block_store_worker.app import main as w
from shared import key_client

GIB = 1024 ** 3
PASS = "c2VjcmV0LXBhc3NwaHJhc2UtMzItYnl0ZXMhIQ=="
IMAGE = {"id": "11111111-2222-3333-4444-555555555555", "checksum": "a" * 64, "disk_format": "qcow2"}


@pytest.fixture
def env(monkeypatch):
    calls, info = [], {"virtual-size": 1 * GIB, "format": "qcow2"}
    monkeypatch.setattr(key_client, "fetch_passphrase", lambda key_id: PASS)
    monkeypatch.setattr(luks, "run", lambda argv, **kw: calls.append(("qemu-img", argv)))
    monkeypatch.setattr(images.disk_image, "check_header", lambda path: None)   # there is no such file
    monkeypatch.setattr(images.disk_image, "output", lambda argv, **kw: json.dumps(info))
    monkeypatch.setattr(w.lvm, "create", lambda lv, gb, lvm_type="default": calls.append(("lvm.create", lv, gb)) or f"/dev/vg/{lv}")
    monkeypatch.setattr(w.lvm, "delete", lambda lv: calls.append(("lvm.delete", lv)))
    monkeypatch.setattr(w.ceph, "delete", lambda lv: calls.append(("ceph.delete", lv)))
    monkeypatch.setattr(w.ceph, "CEPH_POOL", "volumes")
    monkeypatch.setattr(w.ceph, "CEPH_USER", "cloudx")
    monkeypatch.setattr(w.ceph, "CEPH_CONF", "/etc/ceph/ceph.conf")
    monkeypatch.setattr(w.ceph, "CEPH_KEYRING", "/etc/ceph/k.keyring")
    for name in ("clone_base", "create_base", "base_checksum", "create_from_source"):
        monkeypatch.setattr(w.ceph, name, lambda *a, _n=name, **k: pytest.fail(f"an encrypted volume used ceph.{_n}"))
    monkeypatch.setattr(w.lvm, "create_from_source", lambda *a, **k: pytest.fail("an encrypted volume used lvm.create_from_source"))
    monkeypatch.setattr(w.nfs, "_vol_path", lambda name: __import__("pathlib").Path(f"/mnt/{name}.qcow2"))
    monkeypatch.setattr(images, "CEPH_IMAGE_CLONE", True)

    @contextlib.contextmanager
    def cached(image, fetch):
        calls.append(("cache", image["id"]))
        yield "/var/lib/cloudx/image-cache/img.img"

    monkeypatch.setattr(images.CACHE, "open", cached)
    monkeypatch.setattr(w.images, "record", lambda ref, url: IMAGE)
    monkeypatch.setattr(w, "conductor_update_volume", lambda vid, f: calls.append(("update", f["status"], f.get("path"))))
    monkeypatch.setattr(w, "conductor_mark_volume_error", lambda vid, msg: calls.append(("error", msg)))
    return calls, info


def _args(backend, **extra):
    return {"volume_id": "abc", "size_gb": 5, "backend": backend, "encryption_key_id": "sec-1", "image_ref": IMAGE["id"],
            "_image_api_url": "http://image:8002", **extra}


def _converts(calls):
    return [c[1] for c in calls if c[0] == "qemu-img" and c[1][1] == "convert"]


@pytest.mark.parametrize("backend, target, path", [
    ("lvm", "driver=luks,key-secret=k,file.driver=host_device,file.filename=/dev/vg/vol-abc", "/dev/vg/vol-abc"),
    ("ceph", "driver=luks,key-secret=k,file.driver=rbd,"
             "file.filename=rbd:volumes/vol-abc:id=cloudx:conf=/etc/ceph/ceph.conf:keyring=/etc/ceph/k.keyring", "rbd:volumes/vol-abc"),
    ("nfs", "driver=qcow2,encrypt.key-secret=k,file.driver=file,file.filename=/mnt/vol-abc.qcow2", "/mnt/vol-abc.qcow2"),
])
def test_the_image_is_written_through_the_luks_layer_of_a_new_container(env, backend, target, path):
    calls, _ = env
    w.handle_create_volume(_args(backend))
    creates = [c[1] for c in calls if c[0] == "qemu-img" and c[1][1] == "create"]
    assert len(creates) == 1   # the container, formatted with the key first
    (argv,) = _converts(calls)
    assert argv[:3] == ["qemu-img", "convert", "-n"] and argv[argv.index("--target-image-opts") + 1] == target
    assert argv[argv.index("-f") + 1] == "qcow2" and "/var/lib/cloudx/image-cache/img.img" in argv
    assert any(a.startswith("secret,id=k,file=") for a in argv) and PASS not in " ".join(argv)
    assert ("cache", IMAGE["id"]) in calls and calls[-1] == ("update", "available", path)


def test_an_image_that_does_not_fit_the_encrypted_lvm_volume_is_refused_before_anything_is_made(env):
    calls, info = env
    info["virtual-size"] = 5 * GIB   # the LV is 5 GiB, but the LUKS header takes some of it
    w.handle_create_volume(_args("lvm"))
    assert calls[-1][0] == "error" and "smaller than the image" in calls[-1][1]
    assert not [c for c in calls if c[0] in ("lvm.create", "qemu-img")]


def test_a_failed_write_removes_the_container(env, monkeypatch):
    calls, _ = env

    def run(argv, **kw):
        calls.append(("qemu-img", argv))
        if argv[1] == "convert":
            raise RuntimeError("qemu-img convert failed")

    monkeypatch.setattr(luks, "run", run)
    w.handle_create_volume(_args("ceph"))
    assert ("ceph.delete", "vol-abc") in calls and calls[-1][0] == "error"


def test_an_image_that_reads_another_file_is_refused(env):
    calls, info = env
    info["backing-filename"] = "/etc/shadow"
    w.handle_create_volume(_args("nfs"))
    assert calls[-1][0] == "error" and "another file" in calls[-1][1]
    assert not [c for c in calls if c[0] == "qemu-img"]


def test_a_plain_image_volume_still_takes_the_old_path(env, monkeypatch):
    calls, _ = env
    monkeypatch.setattr(w.lvm, "create_from_source", lambda lv, src, gb: calls.append(("plain", lv)) or f"/dev/vg/{lv}")
    w.handle_create_volume({**_args("lvm"), "encryption_key_id": None})
    assert ("plain", "vol-abc") in calls and not _converts(calls)
