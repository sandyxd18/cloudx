"""A new thick LV, and the part an LV grows by, are zeroed before a volume uses them. `lvcreate -Z y` zeroes only the first
4 KiB, and LVs are removed without a wipe, so the extents of a deleted volume were handed to the next volume with their
data: a new volume (of any project) could read it. Thin LVs come from a pool that zeroes new blocks itself."""
import pytest

from services.block_store_worker.app.drivers import lvm
from shared.proc import CommandError

GIB = 1024 ** 3


@pytest.fixture
def node(monkeypatch):
    """The commands the driver runs; blockdev answers the sizes in `sizes`, one after the other (the last one stays)."""
    state = {"cmds": [], "sizes": [GIB], "fail": None}

    def fake(cmd, **kw):
        state["cmds"].append((cmd, kw))
        if state["fail"] and cmd[0] == state["fail"]:
            raise CommandError(cmd, 1, "", "boom")
        if cmd[0] == "blockdev":
            return str(state["sizes"].pop(0) if len(state["sizes"]) > 1 else state["sizes"][0])
        return ""

    monkeypatch.setattr(lvm, "LVM_VG_NAME", "vg")
    monkeypatch.setattr(lvm, "_run", fake)
    monkeypatch.setattr(lvm, "run", lambda cmd, **kw: fake(cmd, **kw) and None or type("R", (), {"returncode": 0, "stderr": ""})())
    monkeypatch.setattr(lvm, "succeeds", lambda cmd, **kw: False)
    return state


def names(state):
    return [c[0][0] for c in state["cmds"]]


def zeroes(state):
    return [(c[0], c[1]) for c in state["cmds"] if c[0][0] == "blkdiscard"]


def test_a_new_thick_volume_is_zeroed_whole(node):
    lvm.create("vol-a", 1)
    [(cmd, kw)] = zeroes(node)
    assert cmd == ["blkdiscard", "--zeroout", "--offset", "0", "--length", str(GIB), "/dev/vg/vol-a"]
    assert names(node).index("lvcreate") < names(node).index("blkdiscard")


def test_the_time_allowed_grows_with_the_size(node):
    node["sizes"] = [500 * GIB]
    lvm.create("vol-big", 500)
    [(_, kw)] = zeroes(node)
    assert kw["timeout"] >= 500 * GIB / lvm.ZERO_BYTES_PER_SECOND


def test_a_volume_from_an_image_is_zeroed_before_the_image_is_written(node):
    lvm.create_from_source("vol-img", "/tmp/image.raw", 1)
    order = names(node)
    assert zeroes(node)[0][0][-1] == "/dev/vg/vol-img"
    assert order.index("lvcreate") < order.index("blkdiscard") < order.index("qemu-img")


def test_extend_zeroes_only_the_part_the_volume_grew_by(node):
    node["sizes"] = [GIB, 3 * GIB]
    lvm.extend("vol-a", 3, resize_fs=False)
    [(cmd, _)] = zeroes(node)
    assert cmd == ["blkdiscard", "--zeroout", "--offset", str(GIB), "--length", str(2 * GIB), "/dev/vg/vol-a"]
    assert names(node).index("lvextend") < names(node).index("blkdiscard")


def test_extend_zeroes_before_the_file_system_is_grown(node):
    node["sizes"] = [GIB, 2 * GIB]
    lvm.extend("vol-a", 2)
    order = names(node)
    assert order.index("blkdiscard") < order.index("resize2fs")


def test_grow_zeroes_the_new_part(node):
    node["sizes"] = [GIB, GIB + 8 * 1024 ** 2]
    lvm.grow("vol-a", GIB + 5 * 1024 ** 2)
    [(cmd, _)] = zeroes(node)
    assert cmd[3:6] == [str(GIB), "--length", str(8 * 1024 ** 2)]


def test_a_volume_that_did_not_grow_is_not_zeroed(node):
    node["sizes"] = [GIB]
    lvm.grow("vol-a", GIB)
    assert zeroes(node) == []


def test_a_thin_volume_is_left_to_the_pool(node, monkeypatch):
    monkeypatch.setattr(lvm, "ensure_thin_pool", lambda vg: None)
    lvm.create("vol-t", 1, lvm_type="thin")
    assert zeroes(node) == []


def test_a_new_volume_that_could_not_be_zeroed_is_removed_and_the_create_fails(node):
    node["fail"] = "blkdiscard"
    with pytest.raises(CommandError):
        lvm.create("vol-a", 1)
    assert ["lvremove", "-f", "vg/vol-a"] == node["cmds"][-1][0][:3]
