"""The CSI driver on the nodes of a cluster, without gRPC and without disks."""
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location("csi", Path(__file__).parents[2] / "services/k8s_engine/app/csi.py")
csi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(csi)
pack, Message, GIB = csi.pack, csi.Message, csi.GIB

VOL = "0b0b09c6-0362-414c-aaaf-8b73669078f1"
RWO, RWX = pack((1, 1)), pack((1, 5))
FS = pack((2, pack((1, "ext4"))), (3, RWO))
BLOCK = pack((1, b""), (3, RWO))


def test_messages_are_those_of_protobuf():
    # made with the classes that protoc generates: ControllerPublishVolumeRequest(volume_id="v", node_id="n", readonly=True, volume_context={"a": "b"}, volume_capability=...)
    official = bytes.fromhex("0a0176" "12016e" "1a0c" "12060a0465787434" "1a020801" "2001" "3206" "0a0161" "120162")
    assert pack((1, "v"), (2, "n"), (3, FS), (4, True), (6, {"a": "b"})) == official
    m = Message(official)
    assert (m.text(1), m.text(2), m.num(4), m.map(6), m.sub(3).sub(2).text(1), m.sub(3).sub(3).num(1)) == ("v", "n", 1, {"a": "b"}, "ext4", 1)
    assert Message(pack((1, 5 * GIB))).num(1) == 5 * GIB and Message().text(9) == "" and not Message().has(9)
    assert Message(b"\x0d\x01\x02\x03\x04\x11" + b"\0" * 8 + b"\x1a\x01x").text(3) == "x"   # numbers of a fixed size are passed over


@pytest.mark.parametrize("bad", [b"\x0a\x05ab", b"\x0b", b"\x0a"])
def test_half_a_message_is_refused(bad):
    with pytest.raises((ValueError, IndexError)):
        Message(bad)


# --- the controller ---

class Cloud:
    """What k8s-engine-api does; `slow`: so many answers until a volume is ready or gone."""
    def __init__(self):
        self.v, self.log, self.slow, self.fail = {}, [], 0, {}

    def ask(self, method, path="", body=None):
        self.log.append((method, path, body))
        what = path.rsplit("/", 1)[-1] if path.count("/") == 2 else method
        if what in self.fail:
            raise csi.Failed(*self.fail[what])
        self.slow -= 1
        if method == "POST" and not path:
            self.v.setdefault("id", VOL)
            self.v.update(size_gb=body["size_gb"], status="creating" if self.slow >= 0 else "available", node=self.v.get("node"))
        elif method == "DELETE":
            return (202 if self.slow >= 0 else 204), None
        elif what == "attach":
            self.v["node"] = body["node"]
        elif what == "extend":
            self.v["wish"] = body["size_gb"]
            self.v["status"] = "extending"
        elif self.v.get("status") == "extending" and self.slow < 0:
            self.v.update(status="available", size_gb=self.v["wish"])
        return 200, dict(self.v)


@pytest.fixture
def cloud(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(csi.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(csi.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    return Cloud()


@pytest.fixture
def ask(cloud):
    table = csi.methods(cloud, "n1")
    return lambda name, *fields: Message(next(f for k, f in table.items() if k.endswith("/" + name))(Message(pack(*fields))))


def refused(ask, code, *a):
    with pytest.raises(csi.Failed) as e:
        ask(*a)
    assert e.value.code == code, e.value
    return str(e.value)


def test_a_claim_becomes_a_volume(ask, cloud):
    cloud.slow = 2
    v = ask("CreateVolume", (1, "pvc-1"), (2, pack((1, 5 * GIB - 7))), (3, FS), (4, {"type": "ceph", "csi.storage.k8s.io/pvc/name": "data", "csi.storage.k8s.io/pvc/namespace": "shop"})).sub(1)
    assert (v.text(2), v.num(1)) == (VOL, 5 * GIB) and len(cloud.log) == 3
    assert cloud.log[0] == ("POST", "", {"name": "pvc-1", "size_gb": 5, "volume_type": "ceph", "claim": "shop/data"})


def test_it_does_not_wait_for_ever(ask, cloud):
    cloud.slow = 1000
    refused(ask, "DEADLINE_EXCEEDED", "CreateVolume", (1, "pvc-1"), (3, FS))
    refused(ask, "DEADLINE_EXCEEDED", "DeleteVolume", (1, VOL))


@pytest.mark.parametrize("code, fields", [
    ("INVALID_ARGUMENT", [(3, FS)]),
    ("INVALID_ARGUMENT", [(1, "p"), (3, pack((2, b""), (3, RWX)))]),
    ("INVALID_ARGUMENT", [(1, "p"), (3, pack((2, pack((1, "ntfs"))), (3, RWO)))]),
    ("INVALID_ARGUMENT", [(1, "p"), (3, FS), (4, {"typo": "ceph"})]),
    ("INVALID_ARGUMENT", [(1, "p"), (3, FS), (6, pack((1, b"")))]),
    ("OUT_OF_RANGE", [(1, "p"), (3, FS), (2, pack((1, GIB + 1), (2, GIB + 2)))])])
def test_what_cannot_be_is_refused_before_cloudx_hears_it(ask, cloud, code, fields):
    refused(ask, code, "CreateVolume", *fields)
    assert cloud.log == []


def test_attach_and_detach(ask, cloud):
    ask("ControllerPublishVolume", (1, VOL), (2, "w1"), (3, FS))
    ask("ControllerUnpublishVolume", (1, VOL), (2, "w1"))
    assert cloud.log == [("POST", f"/{VOL}/attach", {"node": "w1"}), ("POST", f"/{VOL}/detach", {"node": "w1"})]
    cloud.fail = {"attach": ("FAILED_PRECONDITION", "in-use"), "detach": ("NOT_FOUND", "gone")}
    refused(ask, "FAILED_PRECONDITION", "ControllerPublishVolume", (1, VOL), (2, "w1"), (3, FS))
    ask("ControllerUnpublishVolume", (1, VOL), (2, "w1"))   # a volume that is gone is on no node
    cloud.fail["detach"] = ("UNAVAILABLE", "away")
    refused(ask, "UNAVAILABLE", "ControllerUnpublishVolume", (1, VOL), (2, "w1"))


@pytest.mark.parametrize("bad", ["", "../nodes", "a/b", "x" * 65])
def test_an_id_that_is_none_goes_nowhere(ask, cloud, bad):
    for name in ("DeleteVolume", "ControllerPublishVolume", "ControllerUnpublishVolume", "ControllerExpandVolume", "NodeStageVolume", "NodeUnpublishVolume"):
        refused(ask, "INVALID_ARGUMENT", name, (1, bad), (2, "w1"), (3, FS))
    assert cloud.log == []


def test_a_larger_claim(ask, cloud):
    cloud.v, cloud.slow = {"id": VOL, "size_gb": 5, "status": "available", "node": None}, 3
    r = ask("ControllerExpandVolume", (1, VOL), (2, pack((1, 8 * GIB))), (4, FS))
    assert (r.num(1), r.num(2)) == (8 * GIB, 1)
    assert ask("ControllerExpandVolume", (1, VOL), (2, pack((1, 8 * GIB))), (4, BLOCK)).num(2) == 0


def test_a_node_that_is_no_master_does_not_answer_for_cloudx():
    with pytest.raises(csi.Failed) as e:
        csi.Cloud(None).ask("GET")
    assert e.value.code == "UNIMPLEMENTED"


def test_one_thing_at_a_time_for_a_volume(cloud):
    busy = csi.Busy()

    def twice(m):
        with pytest.raises(csi.Failed) as e:
            does(m)
        return e.value.code
    does = busy(twice)
    assert does(Message(pack((1, VOL)))) == "ABORTED" and does(Message(pack((1, VOL)))) == "ABORTED" and busy.now == set()


# --- the node ---

class Host:
    """The commands of a node: what is on the disk, what is mounted where."""
    def __init__(self, mp, tmp):
        self.ran, self.fs, self.at, self.break_, self.tmp = [], "", {}, set(), tmp
        self.disk = tmp / "sdb"
        self.disk.write_bytes(b"\0" * 1024 ** 2)
        mp.setattr(csi, "run", self.run)
        mp.setattr(csi, "mounted", lambda p: p in self.at)
        mp.setattr(csi, "disk_of", lambda ref: str(self.disk) if ref == VOL else None)

    def run(self, *cmd, ok=(0,)):
        self.ran.append(" ".join(cmd))
        if self.break_ & {cmd[0], " ".join(cmd[:3])}:
            raise csi.Failed("INTERNAL", "broken")
        if cmd[0] == "blkid":
            return SimpleNamespace(returncode=0 if self.fs else 2, stdout=self.fs + "\n")
        if cmd[0].startswith("mkfs."):
            self.fs = cmd[0][5:]
        if cmd[0] == "mount" and "remount,bind,ro" not in cmd:
            self.at[cmd[-1]] = cmd[-2]
        if cmd[0] == "umount":
            del self.at[cmd[1]]
        return SimpleNamespace(returncode=0, stdout=str(8 * GIB) if cmd[0] == "blockdev" else "")

    def did(self, what):
        return [c for c in self.ran if c.startswith(what)]


@pytest.fixture
def host(monkeypatch, tmp_path):
    return Host(monkeypatch, tmp_path)


def test_a_new_disk_gets_a_file_system_once(ask, host):
    stage, target = str(host.tmp / "stage"), str(host.tmp / "pod" / "mount")
    ask("NodeStageVolume", (1, VOL), (3, stage), (4, pack((2, pack((1, "ext4"), (2, "noatime"))), (3, RWO))))
    assert host.did("mkfs") == [f"mkfs.ext4 -F -m0 {host.disk}"] and host.did("mount") == [f"mount -t ext4 -o defaults,noatime {host.disk} {stage}"]
    ask("NodePublishVolume", (1, VOL), (3, stage), (4, target), (5, FS))
    ask("NodePublishVolume", (1, VOL), (3, stage), (4, target), (5, FS))
    assert host.did("mount --bind") == [f"mount --bind {stage} {target}"] and os.path.isdir(target)
    for _ in range(2):
        ask("NodeUnpublishVolume", (1, VOL), (2, target))
        ask("NodeUnstageVolume", (1, VOL), (2, stage))
    assert host.at == {} and not os.path.exists(target)
    ask("NodeStageVolume", (1, VOL), (3, stage), (4, FS))
    assert len(host.did("mkfs")) == 1 and host.did("fsck.ext4")


def test_a_disk_with_something_on_it_is_never_formatted(ask, host):
    host.disk.write_bytes(b"\0" * 4096 + b"x" + b"\0" * (1024 ** 2 - 4097))
    assert "left alone" in refused(ask, "INTERNAL", "NodeStageVolume", (1, VOL), (3, "/s"), (4, FS))
    host.disk.write_bytes(b"\0" * 100)   # it cannot be read to the end
    refused(ask, "INTERNAL", "NodeStageVolume", (1, VOL), (3, "/s"), (4, FS))
    host.break_ = {"blkid"}
    refused(ask, "INTERNAL", "NodeStageVolume", (1, VOL), (3, "/s"), (4, FS))
    host.break_, host.fs = set(), "xfs"
    ask("NodeStageVolume", (1, VOL), (3, str(host.tmp / "s")), (4, pack((2, pack((1, "xfs"))), (3, RWO))))
    assert host.did("mkfs") == [] and host.did("fsck") == []


def test_a_disk_that_is_not_there_yet(ask, host):
    refused(ask, "UNAVAILABLE", "NodeStageVolume", (1, "other"), (3, "/s"), (4, FS))
    assert host.ran == []


def test_without_the_mount_a_pod_does_not_write_to_the_disk_of_the_node(ask, host):
    refused(ask, "FAILED_PRECONDITION", "NodePublishVolume", (1, VOL), (3, "/s"), (4, str(host.tmp / "t")), (5, FS))
    assert host.ran == [] and not (host.tmp / "t").exists()


def test_read_only_or_not_at_all(ask, host):
    host.at["/s"] = "x"
    target = str(host.tmp / "t")
    host.break_ = {"mount -o remount,bind,ro"}
    refused(ask, "INTERNAL", "NodePublishVolume", (1, VOL), (3, "/s"), (4, target), (5, FS), (6, True))
    assert target not in host.at
    host.break_ = set()
    ask("NodePublishVolume", (1, VOL), (3, "/s"), (4, target), (5, FS), (6, True))
    assert target in host.at


def test_a_raw_disk(ask, host):
    target = str(host.tmp / "pods" / "dev")
    ask("NodeStageVolume", (1, VOL), (3, "/s"), (4, BLOCK))
    assert host.ran == []
    ask("NodePublishVolume", (1, VOL), (3, "/s"), (4, target), (5, BLOCK))
    assert host.ran == [f"mount --bind {host.disk} {target}"] and os.path.isfile(target)
    ask("NodeUnpublishVolume", (1, VOL), (2, target))
    assert not os.path.exists(target)


def test_files_in_a_target_that_is_not_mounted_stay(ask, host):
    (host.tmp / "t").mkdir()
    (host.tmp / "t" / "file").write_text("x")
    with pytest.raises(OSError):
        ask("NodeUnpublishVolume", (1, VOL), (2, str(host.tmp / "t")))
    assert (host.tmp / "t" / "file").exists()


def test_the_file_system_grows(ask, host):
    host.fs = "ext4"
    assert ask("NodeExpandVolume", (1, VOL), (2, "/p"), (5, FS)).num(1) == 8 * GIB and host.did("resize2fs") == [f"resize2fs {host.disk}"]
    host.fs = "xfs"
    ask("NodeExpandVolume", (1, VOL), (2, "/p"), (5, FS))
    assert host.did("xfs_growfs") == ["xfs_growfs /p"]
    host.ran.clear()
    ask("NodeExpandVolume", (1, VOL), (2, "/p"), (5, BLOCK))
    assert len(host.ran) == 1


def test_how_full_it_is(ask, host):
    refused(ask, "NOT_FOUND", "NodeGetVolumeStats", (1, VOL), (2, str(host.tmp)))
    host.at[str(host.tmp)] = "x"
    size, files = ask("NodeGetVolumeStats", (1, VOL), (2, str(host.tmp))).subs(1)
    assert size.num(2) >= size.num(3) > 0 and size.num(4) == 1 and files.num(4) == 2


def test_the_disk_is_found_by_its_serial_number(monkeypatch, tmp_path):
    for name, serial in (("sda", None), ("sdb", b"other"), ("sdc", VOL.encode())):
        (tmp_path / name / "device").mkdir(parents=True)
        if serial:
            (tmp_path / name / "device" / "vpd_pg80").write_bytes(bytes([0, 0x80, 0, len(serial)]) + serial)
    monkeypatch.setattr(csi, "SYS", str(tmp_path))
    assert csi.disk_of(VOL) == "/dev/sdc" and csi.disk_of(VOL[:20]) is None


def test_mounted_reads_the_table_of_the_kernel():
    assert csi.mounted("/proc") and not csi.mounted("/proc/self") and not csi.mounted("/not/there")


@pytest.fixture
def master(monkeypatch, tmp_path):
    share = tmp_path / "share"
    share.mkdir()
    (share / "csi.yaml").write_text("kind: CSIDriver\n")
    for n in ("csi-a-v1.tar", "csi-b-v1.tar"):
        (share / n).write_text("x")
    m = SimpleNamespace(share=share, there=tmp_path / "server" / "manifests" / "cloudx-csi.yaml", ran=[], down=0, slept=0)

    def run(*cmd, ok=(0,)):
        assert not m.there.exists() or m.done, "the pods would look for the images in the registry"
        if m.down:
            m.down -= 1
            raise csi.Failed("INTERNAL", "no containerd yet")
        m.ran.append(" ".join(cmd))
    m.done = False
    monkeypatch.setattr(csi, "SHARE", str(share))
    monkeypatch.setattr(csi, "MANIFEST", str(m.there))
    monkeypatch.setattr(csi, "run", run)
    monkeypatch.setattr(csi.time, "sleep", lambda s: setattr(m, "slept", m.slept + 1))
    return m


def test_a_master_gets_the_helpers_and_then_the_objects(master):
    """K3s does not import them itself: that would hold up every node, and workers do not need them."""
    master.down = 3
    csi.tell_k3s()
    assert master.ran == [f"/usr/local/bin/k3s ctr -n k8s.io images import {master.share}/csi-{n}-v1.tar" for n in "ab"] and master.slept == 3
    assert master.there.read_text() == "kind: CSIDriver\n" and master.there.stat().st_mode & 0o777 == 0o600


def test_what_k3s_has_is_not_written_again(master):
    csi.tell_k3s()
    before, master.done = master.there.stat().st_mtime_ns, True
    master.ran.clear()
    csi.tell_k3s()
    assert master.there.stat().st_mtime_ns == before and master.ran == []
    (master.share / "csi.yaml").write_text("kind: StorageClass\n")   # another image of the node has other helpers
    csi.tell_k3s()
    assert master.there.read_text() == "kind: StorageClass\n" and len(master.ran) == 2 and [p.name for p in master.there.parent.iterdir()] == ["cloudx-csi.yaml"]
