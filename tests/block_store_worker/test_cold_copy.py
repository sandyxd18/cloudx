"""Cold copy of a detached volume to another backend (LVM, Ceph, NFS): qemu-img reads the old volume and writes the new one
directly, with no file in between. An encrypted volume is opened through its LUKS layer on both sides with the same key, so a
LUKS container (LVM, Ceph) becomes an encrypted qcow2 (NFS) and back, and the guest sees the same bytes. A copy that fails or
is cancelled leaves no new volume behind."""
import json
import subprocess

import pytest

from services.block_store_worker.app import cold_copy, luks
from services.block_store_worker.app.drivers import ceph, lvm, nfs
from shared import key_client
from shared.proc import Cancelled

GIB = 1024 ** 3
LV = "vol-111111112222333344445555"
LVM_PATH = f"/dev/vg/{LV}"
NFS_PATH = f"/srv/nfs/{LV}.qcow2"
RBD = f"rbd:pool/{LV}"
PATHS = {"lvm": LVM_PATH, "ceph": RBD, "nfs": NFS_PATH}


@pytest.fixture
def env(monkeypatch):
    seen = {"calls": [], "copies": [], "info": [], "size": 2 * GIB, "existing": set()}

    def info(cmd, **kw):
        seen["info"].append(cmd)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"virtual-size": seen["size"]}), "")

    def copy(cmd, *, cancelled, every=5, timeout=None, secrets=()):
        seen["copies"].append(cmd)
        seen["timeout"] = timeout
        if seen.get("cancel"):
            raise Cancelled("qemu-img was cancelled")
        if seen.get("fail"):
            raise RuntimeError("I/O error")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cold_copy, "run", info)
    monkeypatch.setattr(cold_copy, "run_cancellable", copy)
    note = lambda *c: seen["calls"].append(c)   # noqa: E731
    monkeypatch.setattr(lvm, "exists", lambda name: ("lvm", name) in seen["existing"])
    monkeypatch.setattr(lvm, "create", lambda name, size, **kw: note("lvm.create", name, size) or LVM_PATH)
    monkeypatch.setattr(lvm, "grow", lambda name, size: note("lvm.grow", name, size))
    monkeypatch.setattr(lvm, "delete", lambda name: note("lvm.delete", name))
    monkeypatch.setattr(ceph, "exists", lambda name: ("ceph", name) in seen["existing"])
    monkeypatch.setattr(ceph, "create", lambda name, size: note("ceph.create", name, size) or f"rbd:pool/{name}")
    monkeypatch.setattr(ceph, "delete", lambda name: note("ceph.delete", name))
    monkeypatch.setattr(ceph, "pool", lambda: "pool")
    monkeypatch.setattr(ceph, "qemu_target", lambda name: f"rbd:pool/{name}:conf=/etc/ceph/ceph.conf")
    monkeypatch.setattr(nfs, "exists", lambda name: ("nfs", name) in seen["existing"])
    monkeypatch.setattr(nfs, "create", lambda name, size, **kw: note("nfs.create", name, size) or NFS_PATH)
    monkeypatch.setattr(nfs, "delete", lambda name: note("nfs.delete", name))
    monkeypatch.setattr(nfs, "_vol_path", lambda name: NFS_PATH)
    monkeypatch.setattr(luks, "create_exact", lambda backend, name, size_gb, size, key_id:
                        note("luks.create_exact", backend, name, size_gb, size, key_id) or PATHS[backend])
    monkeypatch.setattr(key_client, "fetch_passphrase", lambda key_id: "pass-" + key_id)
    return seen


def copy(source, target, key_id=None, cancelled=lambda: False):
    return cold_copy.copy(source, PATHS[source], target, LV, 2, key_id, cancelled, timeout=900)


@pytest.mark.parametrize("source,target,src,dst", [
    ("lvm", "nfs", ["-f", "raw", LVM_PATH], ["-O", "qcow2", NFS_PATH]),
    ("nfs", "lvm", ["-f", "qcow2", NFS_PATH], ["-O", "raw", LVM_PATH]),
    ("ceph", "nfs", ["-f", "raw", f"rbd:pool/{LV}:conf=/etc/ceph/ceph.conf"], ["-O", "qcow2", NFS_PATH]),
    ("nfs", "ceph", ["-f", "qcow2", NFS_PATH], ["-O", "raw", f"rbd:pool/{LV}:conf=/etc/ceph/ceph.conf"]),
    ("lvm", "ceph", ["-f", "raw", LVM_PATH], ["-O", "raw", f"rbd:pool/{LV}:conf=/etc/ceph/ceph.conf"]),
    ("ceph", "lvm", ["-f", "raw", f"rbd:pool/{LV}:conf=/etc/ceph/ceph.conf"], ["-O", "raw", LVM_PATH]),
])
def test_one_qemu_img_reads_the_old_volume_and_writes_the_new_one_directly(env, source, target, src, dst):
    path = copy(source, target)

    assert path == PATHS[target]
    [argv] = env["copies"]
    assert argv == ["qemu-img", "convert", "-n", "--target-is-zero", src[0], src[1], dst[0], dst[1], src[2], dst[2]]
    assert env["timeout"] == 900
    assert not any("tmp" in str(a) for a in argv)


def test_the_new_volume_is_made_first_with_the_size_of_the_old_one(env):
    copy("nfs", "lvm")
    copy("lvm", "nfs")
    copy("nfs", "ceph")

    assert ("lvm.create", LV, 2) in env["calls"] and ("lvm.grow", LV, 2 * GIB) in env["calls"]
    assert ("nfs.create", LV, 2) in env["calls"] and ("ceph.create", LV, 2) in env["calls"]
    assert env["info"][0][:2] == ["qemu-img", "info"]


def test_a_source_bigger_than_its_size_in_gb_gets_a_target_that_holds_all_of_it(env):
    env["size"] = 2 * GIB + 8 * 1024 * 1024   # an LV grown a few MiB by an earlier move

    copy("lvm", "nfs")
    copy("lvm", "ceph")

    assert ("nfs.create", LV, 3) in env["calls"] and ("ceph.create", LV, 3) in env["calls"]


@pytest.mark.parametrize("source,target", [("lvm", "nfs"), ("nfs", "lvm"), ("ceph", "nfs"), ("nfs", "ceph"), ("lvm", "ceph")])
def test_an_encrypted_volume_is_copied_through_its_luks_layer_with_the_same_key(env, source, target):
    env["size"] = 2 * GIB - 16 * 1024 * 1024   # what the guest sees of the old volume

    path = copy(source, target, key_id="key-1")

    assert path == PATHS[target]
    assert ("luks.create_exact", target, LV, 2, 2 * GIB - 16 * 1024 * 1024, "key-1") in env["calls"]
    [argv] = env["copies"]
    assert argv[:3] == ["qemu-img", "convert", "-n"] and "--target-is-zero" not in argv   # a fresh container does not read as zeros
    secret = argv[argv.index("--object") + 1]
    assert secret.startswith("secret,id=k,file=") and "pass-key-1" not in " ".join(argv)
    src = argv[argv.index("--image-opts") + 1]
    dst = argv[argv.index("--target-image-opts") + 1]
    assert src == luks.target_opts(source, LV, PATHS[source]) or (source == "ceph" and src.startswith("driver=luks"))
    assert dst == luks.target_opts(target, LV, PATHS[target])
    [info] = env["info"]
    assert "--image-opts" in info and info[info.index("--image-opts") + 1] == src   # the guest's size, read through the key


def test_a_new_volume_name_that_is_taken_already_is_refused_and_left_alone(env):
    env["existing"].add(("nfs", LV))

    with pytest.raises(RuntimeError, match="already has a file"):
        copy("lvm", "nfs")

    assert env["copies"] == [] and ("nfs.delete", LV) not in env["calls"]


@pytest.mark.parametrize("what", ["fail", "cancel"])
@pytest.mark.parametrize("target,removed", [("nfs", "nfs.delete"), ("lvm", "lvm.delete"), ("ceph", "ceph.delete")])
def test_a_copy_that_fails_or_is_cancelled_removes_the_half_made_new_volume(env, what, target, removed):
    env[what] = True
    source = "ceph" if target != "ceph" else "nfs"

    with pytest.raises(Cancelled if what == "cancel" else RuntimeError):
        copy(source, target)

    assert (removed, LV) in env["calls"]
    assert not any(c[0].endswith(".delete") and c[0].split(".")[0] == source for c in env["calls"])   # the old one stays


def test_the_copy_asks_the_caller_whether_it_was_cancelled(env, monkeypatch):
    asked = {}

    def copy_cmd(cmd, *, cancelled, every=5, timeout=None, secrets=()):
        asked["answer"] = cancelled()
        asked["every"] = every
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cold_copy, "run_cancellable", copy_cmd)

    copy("lvm", "nfs", cancelled=lambda: "yes")

    assert asked == {"answer": "yes", "every": cold_copy.POLL_SECONDS} and cold_copy.POLL_SECONDS == 5
