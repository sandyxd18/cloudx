"""The worker with shares in Ceph: a disk is open on one node only, and a share network can go to another node and come back."""
import json

import pytest

from tests.file_store.test_worker import add, node, revert, snap, status  # noqa: F401

ME, OTHER = "10.1.0.1:0/", "10.1.0.2:0/77"


class Cluster:
    """The commands rbd and ceph, and file systems on mapped images. One node; `foreign` are clients of others."""
    def __init__(self, n):
        self.n, self.images, self.mapped, self.blocked, self.count, self.down = n, {}, {}, [], 0, False

    def image(self, name, mb=1024, fs=True, **more):
        self.images[name] = {"mb": mb, "fs": mb if fs else 0, "meta": {}, "snaps": {}, "foreign": set(), **more}

    def dev(self, name):
        return next(d for d, x in self.mapped.items() if x == name)

    def name(self, spec):
        return spec.split("/", 1)[1]

    def rbd(self, cmd, line):
        n, a = self.n, cmd[3:]
        assert cmd[1] == "--conf"
        if a[:2] == ["device", "list"]:
            return n.ok(json.dumps([{"pool": "volumes", "name": x, "device": d} for d, x in self.mapped.items()]))
        if self.down:
            return n.bad("rbd: couldn't connect to the cluster!", 1)
        if a[:2] == ["device", "map"]:
            name = self.name(a[2])
            assert name in self.images and name not in self.mapped.values()
            assert not self.images[name]["foreign"] - set(self.blocked), "opened while another node writes to it"
            self.count += 1
            self.mapped[f"/dev/rbd{self.count}"] = name
            return n.ok(f"/dev/rbd{self.count}\n")
        if a[:2] == ["device", "unmap"]:
            assert self.mapped[a[-1]].partition("-")[2] not in {m.removeprefix("r-") for m in n.mounted}, "unmapped while it is mounted"
            del self.mapped[a[-1]]
            return n.ok()
        what, spec = (a[0], a[1]) if a[0] not in ("snap", "image-meta", "lock") else (f"{a[0]} {a[1]}", a[2])
        name, _, at = self.name(spec).partition("@")
        i = self.images.get(name)
        if what == "create":
            assert "layering,exclusive-lock" in a and name not in self.images
            self.image(name, int(n.opt(cmd, "--size")[:-1]), fs=False)
            return n.ok()
        if not i:
            return n.bad(f"rbd: error opening image {name}: (2) No such file or directory", 2)
        return getattr(self, what.replace(" ", "_").replace("-", "_"))(n, a, name, at, i) or n.ok()

    def info(self, n, a, name, at, i):
        return n.ok(json.dumps({"size": i["mb"] * 2 ** 20}))

    def status(self, n, a, name, at, i):
        assert name not in self.mapped.values()
        return n.ok(json.dumps({"watchers": [{"address": x} for x in i["foreign"]]}))

    def lock_ls(self, n, a, name, at, i):
        return n.ok(json.dumps([{"address": x} for x in i["foreign"]]))

    def image_meta_list(self, n, a, name, at, i):
        return n.ok(json.dumps(i["meta"]))

    def image_meta_set(self, n, a, name, at, i):
        i["meta"][a[3]] = a[4]

    def snap_ls(self, n, a, name, at, i):
        return n.ok(json.dumps([{"name": x, "size": s["mb"] * 2 ** 20} for x, s in i["snaps"].items()]))

    def snap_create(self, n, a, name, at, i):
        assert name.partition("-")[2] in self.frozen, "its files are not whole"
        i["snaps"][at] = {"mb": i["mb"], "fs": i["fs"]}

    def snap_rm(self, n, a, name, at, i):
        del i["snaps"][at]

    def snap_purge(self, n, a, name, at, i):
        i["snaps"].clear()

    def snap_rollback(self, n, a, name, at, i):
        assert name not in self.mapped.values()
        i.update(i["snaps"][at])

    def resize(self, n, a, name, at, i):
        mb = int(n.opt(a, "--size")[:-1])
        assert mb > i["mb"] or ("--allow-shrink" in a and i["fs"] <= mb), "cut inside its file system"
        i["mb"] = mb

    def cp(self, n, a, name, at, i):
        self.image(self.name(a[2]), **i["snaps"][at])

    def rename(self, n, a, name, at, i):
        assert name not in self.mapped.values()
        self.images[self.name(a[2])] = self.images.pop(name)

    def rm(self, n, a, name, at, i):
        assert name not in self.mapped.values() and not i["snaps"]
        del self.images[name]

    frozen = ()


@pytest.fixture
def ceph(node, monkeypatch):  # noqa: F811
    m, c = node.m, Cluster(node)
    monkeypatch.setattr(m, "TYPES", ["ceph"])
    monkeypatch.setattr(m.ceph, "run", node.run)
    monkeypatch.setattr(m.ceph, "device_mb", lambda d: c.images[c.mapped[d]]["mb"])
    monkeypatch.setattr(m.ceph, "USER", "")
    m.ceph._known.clear()
    c.frozen = set()
    at = lambda d: c.images[c.mapped[d]]   # noqa: E731

    def mkfs(cmd, line):
        at(cmd[-1])["fs"] = at(cmd[-1])["mb"]
        return node.ok()

    def resize2fs(cmd, line):
        if len(cmd) == 3 and int(cmd[2][:-1]) * 1024 < node.files_mb:
            return node.bad("resize2fs: New size smaller than minimum (123418)", 1)
        at(cmd[1])["fs"] = int(cmd[2][:-1]) * 1024 if len(cmd) == 3 else at(cmd[1])["mb"]
        return node.ok()

    def mount(cmd, line):
        assert at(cmd[-2])["fs"] and c.mapped[cmd[-2]].partition("-")[2] == cmd[-1].rsplit("/", 1)[1].removeprefix("r-")
        node.mounted[cmd[-1].rsplit("/", 1)[1]] = f"rw,{cmd[2]}"
        return node.ok()

    def fsfreeze(cmd, line):
        x = cmd[-1].rsplit("/", 1)[1]
        c.frozen.add(x) if cmd[1] == "-f" else c.frozen.discard(x)
        return node.ok()

    def ceph_(cmd, line):
        assert cmd[3:6] == ["osd", "blocklist", "add"]
        assert int(cmd[7]) > 300 * 86400   # the lock of the image does not keep it out afterwards
        c.blocked.append(cmd[6])
        return node.ok()
    for name, fn in {"do_mkfs_ext4": mkfs, "do_resize2fs": resize2fs, "do_mount": mount, "do_fsfreeze": fsfreeze, "do_ceph": ceph_, "do_rbd": c.rbd}.items():
        monkeypatch.setattr(node, name, fn, raising=False)
    node.state["share_networks"][0].update(share_type="ceph", leave=False)
    node.c = c
    return node


def goes_away(node):  # noqa: F811
    """The API gave everything to another node."""
    gone = {k: list(v) for k, v in node.state.items()}
    for v in node.state.values():
        v.clear()
    return gone


def test_a_share_is_an_image_and_its_server_remembers_its_clients_in_another(ceph):
    s = add(ceph, "a", size=2)
    ceph.m.tick()
    assert s["status"] == "available" and sorted(ceph.c.images) == ["fs-a", "fsr-net1"] and ceph.c.images["fs-a"]["mb"] == 2048
    assert ceph.lvs == {} and "nosuid" in ceph.mounted["a"] and "errors=remount-ro" in ceph.mounted["a"]
    assert f'RecoveryRoot = "{ceph.m.disks.MOUNTS}/r-net1"' in (ceph.m.network.STATE / "net1" / "ganesha.conf").read_text()
    n = len(ceph.calls)
    ceph.m.tick()
    assert not [c for c in ceph.calls[n:] if c[0] == "ceph" or (c[0] == "rbd" and "device" not in c)]   # nothing to do: Ceph is not asked


def test_resized_and_put_back(ceph):
    s = add(ceph, "a", size=2)
    ceph.m.tick()
    x = snap(ceph, "x", "a", size=2)
    ceph.m.tick()
    assert x["status"] == "available" and not ceph.c.frozen
    s.update(status="extending", size_gb=5)
    ceph.m.tick()
    assert s["status"] == "available" and ceph.c.images["fs-a"]["mb"] == ceph.c.images["fs-a"]["fs"] == 5120
    s.update(status="shrinking", size_gb=3)
    ceph.m.tick()
    assert s["status"] == "available" and ceph.c.images["fs-a"]["mb"] == 3072 and ceph.errors == 0
    revert(ceph, s, "x", "t1")
    s["size_gb"] = 2
    ceph.m.tick()
    assert s["status"] == "available" and ceph.c.images["fs-a"]["mb"] == 2048 and "a" in ceph.mounted
    n = len(ceph.ganesha)
    ceph.m.tick()
    assert len(ceph.ganesha) == n   # once
    add(ceph, "b", size=4, snapshot_id="x", snapshot_of="a")
    ceph.m.tick()
    assert status(ceph)["b"] == "available" and ceph.c.images["fs-b"]["fs"] == 4096
    x["status"] = "deleting"
    ceph.m.tick()
    assert ceph.state["snapshots"] == [] and ceph.c.images["fs-a"]["snaps"] == {}


def test_a_share_that_came_from_a_dead_node_is_opened_after_that_one_is_cut_off(ceph):
    for sid in ("a", "b"):
        add(ceph, sid, "available")
        ceph.c.image(f"fs-{sid}", foreign={OTHER + sid})
    ceph.c.image("fsr-net1", 64, foreign={OTHER})
    ceph.state["share_networks"][0]["status"] = "moving"
    ceph.m.tick()
    assert sorted(ceph.c.blocked) == [OTHER, OTHER + "a", OTHER + "b"]
    assert ceph.ganesha == [["a", "b"]] and ceph.state["share_networks"][0]["status"] == "active"


def test_a_node_that_slept_does_not_cut_off_the_one_that_took_over(ceph, monkeypatch):
    add(ceph, "a", "available")
    ceph.c.image("fs-a", foreign={OTHER})
    ceph.c.image("fsr-net1", 64)
    monkeypatch.setattr(ceph.m.ceph, "mine", lambda image: False)
    ceph.m.tick()
    assert ceph.c.blocked == [] and "fs-a" not in ceph.c.mapped.values()


def test_a_disk_that_went_away_while_it_was_opened_is_not_mounted(ceph, monkeypatch):
    """Two nodes that look at the same moment see nobody. The one that lost it finds out before it writes anything."""
    ceph.c.image("fs-a")
    monkeypatch.setattr(ceph.m.ceph, "mine", lambda name: False)
    with pytest.raises(RuntimeError, match="not of this node any more"):
        ceph.m.ceph.mount("a")
    assert not ceph.c.mapped and not ceph.mounted and not ceph.c.blocked


def test_whether_an_image_is_still_of_this_node(ceph):
    add(ceph, "a", "available")
    assert all(ceph.m.still_mine(x) for x in ("fs-a", "fsnew-a", "fsr-net1", "fsnew-r-net1")) and not ceph.m.still_mine("fs-b")


def test_the_server_starts_when_all_its_shares_are_there(ceph, monkeypatch):
    import threading
    monkeypatch.setattr(ceph.m, "PATIENCE", 0.05)
    for sid in ("a", "b"):
        add(ceph, sid, "available")
        ceph.c.image(f"fs-{sid}")
    go, check = threading.Event(), ceph.m.disks.check
    monkeypatch.setattr(ceph.m.disks, "check", lambda d, full=True: (ceph.c.mapped[d] != "fs-b" or go.wait(5)) and check(d, full))
    ceph.m.tick()
    assert ceph.ganesha == [] and ceph.m._waiting == {"net1"}
    go.set()
    ceph.m._jobs["b"].result(5)
    ceph.m.tick()
    assert ceph.ganesha == [["a", "b"]] and not ceph.m._waiting


def test_one_that_does_not_open_does_not_keep_the_others(ceph):
    for sid in ("a", "b"):
        add(ceph, sid, "available")
        ceph.c.image(f"fs-{sid}")
    ceph.fail = {"device map volumes/fs-b": 2}
    ceph.m.tick()
    assert ceph.ganesha == [["a"]] and status(ceph) == {"a": "available", "b": "error"}
    ceph.m.tick()
    assert status(ceph)["b"] == "available" and ceph.ganesha[-1] == ["a", "b"]


def test_letting_go_closes_everything_before_it_is_said(ceph):
    add(ceph, "a")
    ceph.m.tick()
    ceph.state["share_networks"][0].update(leave=True, status="moving")
    ceph.m.tick()
    assert ceph.reports[-1]["share_networks"]["net1"]["status"] == "left"
    assert ceph.c.mapped == {} and ceph.mounted == {} and sorted(ceph.c.images) == ["fs-a", "fsr-net1"] and list(ceph.m.network.STATE.iterdir()) == []


def test_a_node_that_is_back_puts_away_what_is_not_its_own_any_more(ceph):
    add(ceph, "a")
    ceph.m.tick()
    goes_away(ceph)
    real = ceph.do_umount
    ceph.do_umount = lambda cmd, line: real(cmd, line) if "-l" in cmd else ceph.bad("Input/output error", 32)
    ceph.m.tick()
    assert ceph.c.mapped == {} and ceph.mounted == {} and sorted(ceph.c.images) == ["fs-a", "fsr-net1"] and list(ceph.m.network.STATE.iterdir()) == []


def test_after_a_restart_the_rest_of_a_network_of_another_node_goes(ceph):
    d = ceph.m.network.STATE / "net9"
    d.mkdir(parents=True)
    (d / "ceph").touch()
    ceph.m.tick()
    assert not d.exists() and [c for c in ceph.calls if c[0] == "ovs-vsctl" and "del-port" in c]


def test_a_file_system_that_gave_up_is_opened_again(ceph):
    s = add(ceph, "a")
    ceph.m.tick()
    ceph.mounted["a"] = "ro,nosuid"
    n = len(ceph.ganesha)
    ceph.m.tick()
    assert ceph.mounted["a"].startswith("rw") and s["status"] == "available" and ceph.ganesha[n:] == [[], ["a"]] and ceph.errors == 0


def test_ceph_that_does_not_answer_takes_nothing_away(ceph):
    s = add(ceph, "a")
    ceph.m.tick()
    n, ceph.c.down = len(ceph.ganesha), True
    ceph.m.tick()
    assert s["status"] == "available" and len(ceph.ganesha) == n
    ceph.m.ceph._known.clear()   # the worker was started again
    ceph.m.tick()
    assert len(ceph.ganesha) == n and ceph.state["share_networks"][0]["status"] == "error" and "a" in ceph.mounted
    ceph.c.down = False
    ceph.m.tick()
    assert s["status"] == "available" and ceph.state["share_networks"][0]["status"] == "active"


def test_an_image_that_vanished_is_not_replaced(ceph):
    s = add(ceph, "a", "available")
    ceph.m.tick()
    assert s["status"] == "error" and "not on the storage node" in s["status_reason"] and "fs-a" not in ceph.c.images


def test_a_share_that_was_not_made_is_made_again(ceph):
    s = add(ceph, "a")
    ceph.fail = {"mkfs.ext4 -q -E nodiscard": 1}   # the image of the server
    ceph.m.tick()
    ceph.fail = {"rename volumes/fsnew-a": 1}
    ceph.m.tick()
    assert s["status"] == "error"
    ceph.m.tick()
    assert s["status"] == "available" and sorted(ceph.c.images) == ["fs-a", "fsr-net1"]


def test_a_snapshot_that_failed_does_not_leave_the_share_frozen(ceph):
    add(ceph, "a")
    ceph.m.tick()
    x = snap(ceph, "x", "a")
    ceph.fail = {"snap create": 1}
    ceph.m.tick()
    assert x["status"] == "error" and not ceph.c.frozen
    ceph.c.frozen.add("a")   # by a worker that died
    ceph.m.ceph._known.clear()
    ceph.m.tick()
    assert not ceph.c.frozen


def test_deleting(ceph):
    s = add(ceph, "a")
    ceph.m.tick()
    s["status"] = "deleting"
    ceph.m.tick()
    assert ceph.state["shares"] == [] and list(ceph.c.images) == ["fsr-net1"]
    ceph.state["share_networks"][0]["status"] = "deleting"
    ceph.m.tick()
    assert ceph.state["share_networks"] == [] and ceph.c.images == {} == ceph.c.mapped


def test_what_a_node_can_hold(ceph, monkeypatch):
    monkeypatch.setattr(ceph.m, "TYPES", ["lvm", "ceph"])
    monkeypatch.setattr(ceph.m, "_measured", float("-inf"))
    monkeypatch.setattr(ceph.m, "_room", {"ceph": 5})
    ceph.do_vgs = lambda cmd, line: ceph.ok("  42.99\n")
    ceph.do_ceph = lambda cmd, line: ceph.bad("no", 1)
    ceph.m.measure()
    assert ceph.m._room == {"lvm": 42}
