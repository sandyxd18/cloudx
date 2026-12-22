"""A volume of an encrypted image (a LUKS container, with the volume's own copy of the image's key): LVM and Ceph get the
container byte for byte, never decrypted; NFS gets a qcow2 whose LUKS layer qemu-img writes from the container under the
same key. The image must fit what the guest sees, and a failure removes what was made."""
import contextlib
import json

import pytest

from services.block_store_worker.app import encrypted_images, images, luks
from services.block_store_worker.app import main as w
from shared import key_client

GIB = 1024 ** 3
SRC = "/var/lib/cloudx/image-cache/enc.img"
IMAGE = {"id": "11111111-2222-3333-4444-555555555555", "checksum": "a" * 64, "disk_format": "raw",
         "properties": {"cinder_encryption_key_id": "key-img"}}


@pytest.fixture
def env(monkeypatch):
    calls = []
    state = {"info": {"format": "luks", "virtual-size": 1 * GIB, "encrypted": True}, "file_size": 1 * GIB + 2 * 1024 ** 2,
             "fail": False}
    monkeypatch.setattr(key_client, "fetch_passphrase", lambda key_id: "pass")

    def run(argv, **kw):
        calls.append(("run", argv))
        if state["fail"] and argv[1] == "convert":
            raise RuntimeError("qemu-img: write failed")

    monkeypatch.setattr(encrypted_images, "run", run)
    monkeypatch.setattr(luks, "run", lambda argv, **kw: calls.append(("luks", argv)))
    monkeypatch.setattr(encrypted_images, "output", lambda argv, **kw: json.dumps(state["info"]))
    monkeypatch.setattr(images.disk_image, "check_header", lambda path: None)   # there is no such file
    monkeypatch.setattr(images.disk_image, "output", lambda argv, **kw: json.dumps(state["info"]))
    monkeypatch.setattr(encrypted_images.os.path, "getsize", lambda path: state["file_size"])
    monkeypatch.setattr(w.lvm, "create", lambda lv, gb, lvm_type="default": calls.append(("lvm.create", lv, gb)) or f"/dev/vg/{lv}")
    monkeypatch.setattr(w.lvm, "fit", lambda lv, source: calls.append(("lvm.fit", lv, source)))
    monkeypatch.setattr(w.lvm, "delete", lambda lv: calls.append(("lvm.delete", lv)))
    monkeypatch.setattr(w.ceph, "delete", lambda lv: calls.append(("ceph.delete", lv)))

    def ceph_create(lv, source, size_gb, keep_size=False, source_raw=False):
        calls.append(("ceph.create_from_source", lv, source, size_gb, keep_size, source_raw))
        if state["fail"]:
            raise RuntimeError("rbd: write failed")
        return f"rbd:volumes/{lv}"

    monkeypatch.setattr(w.ceph, "create_from_source", ceph_create)
    for name in ("clone_base", "create_base", "base_checksum"):
        monkeypatch.setattr(w.ceph, name, lambda *a, _n=name, **k: pytest.fail(f"an encrypted image used ceph.{_n}"))
    monkeypatch.setattr(w.nfs, "_vol_path", lambda name: __import__("pathlib").Path(f"/mnt/{name}.qcow2"))
    monkeypatch.setattr(images, "CEPH_IMAGE_CLONE", True)

    @contextlib.contextmanager
    def cached(image, fetch):
        yield SRC

    monkeypatch.setattr(images.CACHE, "open", cached)
    monkeypatch.setattr(w.images, "record", lambda ref, url: IMAGE)
    monkeypatch.setattr(w, "conductor_update_volume", lambda vid, f: calls.append(("update", f["status"], f.get("path"))))
    monkeypatch.setattr(w, "conductor_mark_volume_error", lambda vid, msg: calls.append(("error", msg)))
    return calls, state


def _args(backend, **extra):
    return {"volume_id": "abc", "size_gb": 1, "backend": backend, "encryption_key_id": "key-vol", "image_encrypted": True,
            "image_ref": IMAGE["id"], "_image_api_url": "http://image:8002", **extra}


def test_lvm_gets_the_container_byte_for_byte_in_an_lv_big_enough_for_its_header(env):
    calls, _ = env

    w.handle_create_volume(_args("lvm"))

    assert ("lvm.fit", "vol-abc", SRC) in calls
    [cmd] = [c[1] for c in calls if c[0] == "run"]
    assert cmd == ["qemu-img", "convert", "-n", "-f", "raw", "-O", "raw", SRC, "/dev/vg/vol-abc"]
    assert calls[-1] == ("update", "available", "/dev/vg/vol-abc")
    assert not [c for c in calls if c[0] == "luks"], "no new LUKS container: the image is one"


@pytest.mark.parametrize("file_size, keep", [(1 * GIB + 2 * 1024 ** 2, True), (1 * GIB - 2 * 1024 ** 2, False)])
def test_ceph_gets_the_container_as_raw_and_never_shrinks_it(env, file_size, keep):
    calls, state = env
    state["file_size"] = file_size
    state["info"]["virtual-size"] = file_size - 2 * 1024 ** 2

    w.handle_create_volume(_args("ceph"))

    assert ("ceph.create_from_source", "vol-abc", SRC, 1, keep, True) in calls
    assert calls[-1] == ("update", "available", "rbd:volumes/vol-abc")


def test_nfs_gets_a_qcow2_written_from_the_container_with_the_volume_key(env):
    calls, _ = env

    w.handle_create_volume(_args("nfs"))

    [create] = [c[1] for c in calls if c[0] == "luks"]
    assert create[:2] == ["qemu-img", "create"] and "encrypt.format=luks,encrypt.key-secret=k" in create
    [cmd] = [c[1] for c in calls if c[0] == "run"]
    assert cmd[:3] == ["qemu-img", "convert", "-n"]
    assert cmd[cmd.index("--image-opts") + 1] == f"driver=luks,key-secret=k,file.driver=file,file.filename={SRC}"
    assert cmd[cmd.index("--target-image-opts") + 1] == "driver=qcow2,encrypt.key-secret=k,file.driver=file,file.filename=/mnt/vol-abc.qcow2"
    assert "pass" not in " ".join(cmd)
    assert calls[-1] == ("update", "available", "/mnt/vol-abc.qcow2")


@pytest.mark.parametrize("backend", ["lvm", "ceph", "nfs"])
def test_an_image_bigger_than_the_volume_is_refused(env, backend):
    calls, state = env
    state["info"]["virtual-size"] = 2 * GIB

    w.handle_create_volume(_args(backend))

    assert calls[-1][0] == "error" and "smaller than the image" in calls[-1][1]
    assert not [c for c in calls if c[0] in ("lvm.create", "ceph.create_from_source", "luks")]


def test_a_file_that_is_not_a_luks_container_is_refused(env):
    calls, state = env
    state["info"] = {"format": "qcow2", "virtual-size": GIB}

    w.handle_create_volume(_args("lvm"))

    assert calls[-1][0] == "error" and "LUKS" in calls[-1][1]


@pytest.mark.parametrize("backend, cleanup", [("lvm", "lvm.delete"), ("ceph", "ceph.delete")])
def test_a_failed_copy_removes_the_volume(env, backend, cleanup):
    calls, state = env
    state["fail"] = True

    w.handle_create_volume(_args(backend))

    assert (cleanup, "vol-abc") in calls and calls[-1][0] == "error"


def test_a_luks_image_without_its_key_is_not_written_into_a_plain_volume(env):
    """Should block-store not know the image is encrypted, the worker refuses rather than copy a container the guest
    cannot open."""
    calls, _ = env
    args = {k: v for k, v in _args("lvm").items() if k not in ("encryption_key_id", "image_encrypted")}

    w.handle_create_volume(args)

    assert calls[-1][0] == "error" and "encrypted" in calls[-1][1]
