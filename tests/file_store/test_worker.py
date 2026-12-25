"""The worker of the NFS shares: what one broken disk, command or export does to the others."""
import importlib
import os
import threading
from types import SimpleNamespace

import pytest


class Node:
    """The commands of a storage node: LVM and file systems as dicts, and ganesha as a log that answers."""
    def __init__(self, m):
        self.m, self.lvs, self.mounted, self.fail, self.calls = m, {}, {}, {}, []
        self.vg, self.refuse, self.ganesha, self.deaf = True, [], [], False   # refuse: per reload, the shares it will not export
        self.fs, self.files_mb, self.room, self.wait = {}, 0, 100 * 1024, None   # fs: size of the file system on a disk
        self.serving, self.held, self.errors = [], False, 0   # errors: clients that asked for a share while ganesha did not have it

    def ok(self, out=""):
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    def bad(self, text, rc=5):
        return SimpleNamespace(returncode=rc, stdout="", stderr=text)

    def run(self, cmd, check=True, timeout=None, **kw):
        self.calls.append(cmd)
        line = " ".join(cmd)
        for part, times in self.fail.items():
            if part in line and times:
                self.fail[part] -= 1
                return self.bad("it broke")
        if "nft" in cmd:
            self.held = "10.0.0.5/32" in kw["input"]
            return self.ok()
        if "ganesha.nfsd" in cmd or cmd[:2] == ["kill", "-HUP"]:
            self.answer("ganesha.nfsd" in cmd)
            return self.ok()
        return getattr(self, "do_" + cmd[0].replace(".", "_"), lambda *a: self.ok())(cmd, line)

    # --- lvm

    def opt(self, cmd, name):
        return cmd[cmd.index(name) + 1] if name in cmd else None

    def do_lvs(self, cmd, line):
        return self.ok("".join(f"  {n}|{d['mb']}.00|{d['pool']}|{','.join(d['tags'])}|{str(d['meta']) + '.00' if d.get('meta') else ''}\n" for n, d in self.lvs.items()))

    def do_vgs(self, cmd, line):
        return self.ok("  vg-cloudx\n" if self.vg else "")

    def take(self, mb):
        full = sum(d["mb"] + d.get("meta", 0) for d in self.lvs.values() if not d["pool"]) + mb > self.room
        return full and self.bad("  Insufficient free space: 2 extents needed, but only 1 available")

    def do_lvcreate(self, cmd, line):
        name, pool = self.opt(cmd, "-n"), ""
        assert name not in self.lvs, f"{name} exists"
        if "-s" in cmd:
            origin = cmd[-1].split("/")[1]
            assert self.lvs[origin]["pool"], "a snapshot in a pool is of a thin disk"
            assert origin.startswith("fss-") or "-pr" in cmd
            mb, pool, self.fs[name] = self.lvs[origin]["mb"], self.lvs[origin]["pool"], self.fs[origin]
        elif "--thinpool" in cmd:
            mb, pool = int(self.opt(cmd, "-V")[:-1]), self.opt(cmd, "--thinpool").split("/")[1]
            assert pool in self.lvs
        else:
            mb = int(self.opt(cmd, "-L")[:-1])
            if no := self.take(mb):
                return no
        self.lvs[name] = {"mb": mb, "pool": pool, "tags": [t] if (t := self.opt(cmd, "--addtag")) else []}
        if meta := self.opt(cmd, "--poolmetadatasize"):
            self.lvs[name]["meta"] = int(meta[:-1])
        return self.ok()

    def do_lvextend(self, cmd, line):
        d = self.lvs[cmd[-1].rsplit("/", 1)[1]]
        if meta := self.opt(cmd, "--poolmetadatasize"):   # done even when the rest of the command fails for want of room
            if no := self.take(int(meta[1:-1])):
                return no
            d["meta"] += int(meta[1:-1])
            if "-L" not in cmd:
                return self.ok()
        mb = int(self.opt(cmd, "-L")[:-1])
        assert mb > d["mb"], "lvextend to a size that is not larger"
        if not d["pool"] and (no := self.take(mb - d["mb"])):
            return no
        d["mb"] = mb
        return self.ok()

    def do_lvreduce(self, cmd, line):
        name, mb = cmd[-1].rsplit("/", 1)[1], int(self.opt(cmd, "-L")[:-1])
        assert self.fs[name] <= mb < self.lvs[name]["mb"], "the disk is cut inside its file system"
        self.lvs[name]["mb"] = mb
        return self.ok()

    def do_lvrename(self, cmd, line):
        old, new = cmd[2:]
        assert new not in self.lvs
        self.lvs[new], self.fs[new] = self.lvs.pop(old), self.fs.pop(old)
        return self.ok()

    def do_lvremove(self, cmd, line):
        name = cmd[-1].rsplit("/", 1)[1]
        assert name[3:] not in self.mounted, "removed while it is mounted"
        for n in [name, *[n for n, d in self.lvs.items() if d["pool"] == name]]:
            del self.lvs[n]
        return self.ok()

    def do_lvconvert(self, cmd, line):
        name, pool, origin = cmd[-1].split("/")[1], self.opt(cmd, "--thinpool").split("/")[1], self.opt(cmd, "--originname")
        self.lvs[origin] = {**self.lvs[name]}
        self.lvs[name] = {**self.lvs[name], "pool": pool}
        return self.ok()

    # --- file systems

    def do_kill(self, cmd, line):
        for f in self.m.network.STATE.glob("*/ganesha.pid"):
            f.unlink()
            self.serving = []
        return self.ok()

    def do_mkfs_ext4(self, cmd, line):
        name = cmd[-1].rsplit("/", 1)[1]
        self.fs[name] = self.lvs[name]["mb"]
        return self.ok()

    def do_resize2fs(self, cmd, line):
        name = cmd[1].rsplit("/", 1)[1]
        if len(cmd) == 3 and int(cmd[2][:-1]) * 1024 < self.files_mb:
            return self.bad("resize2fs: New size smaller than minimum (123418)", 1)
        self.fs[name] = int(cmd[2][:-1]) * 1024 if len(cmd) == 3 else self.lvs[name]["mb"]
        assert len(cmd) == 2 or name[3:] not in self.mounted, "made smaller while it is mounted"
        return self.ok()

    def do_e2image(self, cmd, line):
        if self.wait:
            self.wait.wait(5)
        self.fs[cmd[-1].rsplit("/", 1)[1]] = self.fs[cmd[-2].rsplit("/", 1)[1]]
        return self.ok()

    def do_findmnt(self, cmd, line):
        how = self.mounted.get(cmd[-1].rsplit("/", 1)[1])
        return self.ok(how + "\n") if how else self.bad("", 1)

    def do_mount(self, cmd, line):
        sid = cmd[-1].rsplit("/", 1)[1]
        assert f"fs-{sid}" in self.lvs and f"fs-{sid}" in self.fs
        self.mounted[sid] = f"rw,{cmd[2]}"
        return self.ok()

    def do_umount(self, cmd, line):
        sid = cmd[-1].rsplit("/", 1)[1]
        if sid in self.serving:
            return self.bad("target is busy", 32)
        del self.mounted[sid]
        return self.ok()

    def answer(self, start):
        d = next(d for d in self.m.network.STATE.iterdir() if (d / "ganesha.conf").exists())
        cfg = (d / "ganesha.conf").read_text()
        self.ganesha.append([ln.split('"/')[1][:-2] for ln in cfg.splitlines() if "Pseudo" in ln])
        self.serving = self.ganesha[-1]
        assert all(s in self.mounted for s in self.serving), "exported without its files"
        if len(self.ganesha) > 1 and not self.held:
            self.errors += len(set(self.ganesha[-2]) - set(self.ganesha[-1]))
        if self.deaf:
            return
        bad = self.refuse.pop(0) if self.refuse else []
        text = ":EVENT :             NFS SERVER INITIALIZED\n" if start else ":EVENT :Reread exports complete\n"
        for s in bad:
            line = next(i for i, ln in enumerate(cfg.splitlines(), 1) if f'"/{s}"' in ln)
            text += f"x[sigmgr] config_errs_to_log :CONFIG :CRIT :Config File ({d}/ganesha.conf:{line}): 1 validation errors in block EXPORT\n"
        with (d / "ganesha.log").open("a") as f:
            f.write(text)
        (d / "ganesha.pid").write_text("1\n")   # pid 1 is always alive


@pytest.fixture
def node(monkeypatch, tmp_path):
    m = importlib.import_module("services.file_store_worker.app.main")
    monkeypatch.setattr(m.disks, "MOUNTS", tmp_path / "mnt")
    monkeypatch.setattr(m.network, "STATE", tmp_path / "state")
    monkeypatch.setattr(m.disks, "VG", "vg-cloudx")
    monkeypatch.setattr(m.disks, "used_bytes", lambda sid: 4096)
    monkeypatch.setattr(m.disks.time, "sleep", lambda s: None)
    monkeypatch.setattr(m.network, "ensure_netns", lambda n: None)
    monkeypatch.setattr(m.network, "WAIT", 0.2)
    monkeypatch.setattr(m.network, "is_ganesha", lambda pid: True)
    for kept in (m.network._applied, m.network._held, m._jobs, m._usage):
        kept.clear()
    n = Node(m)
    monkeypatch.setattr(m.disks, "run", n.run)
    monkeypatch.setattr(m.network, "run", n.run)
    n.state = {"share_networks": [{"id": "net1", "ip": "10.0.0.9", "status": "active", "status_reason": None}], "shares": [], "snapshots": []}
    n.reports = []

    def post(url, json, **kw):
        n.reports.append(json)
        for kind, said in json.items():
            for row in list(n.state[kind]):
                o = said.get(row["id"], {})
                if o.get("status"):
                    assert o["was"] == row["status"]
                    if o["status"] == "deleted":
                        n.state[kind].remove(row)
                        continue
                    row.update(status=o["status"], status_reason=o["status_reason"])
                    if o["status"] == "available":
                        row["ready"] = True
                    if o.get("size_gb"):
                        row.update(size_gb=o["size_gb"], task=None)
        return SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setattr(m.requests, "get", lambda *a, **k: SimpleNamespace(raise_for_status=lambda: None, json=lambda: n.state))
    monkeypatch.setattr(m.requests, "post", post)
    monkeypatch.setattr(m.catalog, "url", lambda s: "http://api")
    return n


def add(node, sid, status="creating", lv=False, size=1, **more):
    """`lv`: with a disk, as a worker of 1.0 made it."""
    node.state["shares"].append({"id": sid, "share_network_id": "net1", "size_gb": size, "status": status, "status_reason": None, "ready": status != "creating",
                                 "snapshot_id": None, "revert_to": None, "task": None, "export_id": len(node.state["shares"]) + 1,
                                 "rules": [{"to": "10.0.0.5/32", "level": "rw"}], **more})
    if lv:
        node.lvs[f"fs-{sid}"] = {"mb": size * 1024, "pool": "", "tags": []}
        node.fs[f"fs-{sid}"] = size * 1024
        node.mounted[sid] = "rw,relatime"
    return node.state["shares"][-1]


def snap(node, x, share, status="creating", size=1):
    node.state["snapshots"].append({"id": x, "share_id": share, "size_gb": size, "status": status})
    return node.state["snapshots"][-1]


def status(node):
    return {s["id"]: s["status"] for s in node.state["shares"]}


def test_a_new_share_is_available_once_ganesha_exports_it(node):
    add(node, "b")
    node.m.tick()
    assert status(node) == {"b": "available"} and node.ganesha == [["b"]]

    add(node, "a")
    node.m.tick()
    assert status(node) == {"b": "available", "a": "available"} and node.ganesha[-1] == ["b", "a"]
    done = len(node.reports), len(node.ganesha)
    node.m.tick()
    assert (len(node.reports), len(node.ganesha)) == done   # nothing changed: no reload, no report


def test_ganesha_is_asked_again_when_it_refuses_a_share_and_then_the_share_says_so(node):
    add(node, "b", "available", lv=True)
    node.m.tick()

    add(node, "a")
    node.refuse = [["a"]]   # refused once: a reload later it is exported
    node.m.tick()
    assert status(node) == {"b": "available", "a": "available"}

    add(node, "c")
    node.refuse = [["c"], ["c"]]
    node.m.tick()
    assert status(node) == {"b": "available", "a": "available", "c": "error"}
    node.m.tick()   # and it is not left at that
    assert status(node)["c"] == "available"


def test_a_share_is_not_available_while_ganesha_does_not_answer(node):
    add(node, "a")
    node.deaf = True
    node.m.tick()
    assert status(node) == {"a": "creating"}
    node.deaf = False
    node.m.tick()
    assert status(node) == {"a": "available"}


def test_disks_that_cannot_be_listed_change_nothing(node):
    add(node, "a", "available", lv=True)
    node.m.tick()
    before, said = list(node.ganesha), len(node.reports)
    node.state["share_networks"].append({"id": "net2", "ip": "10.0.0.8", "status": "creating"})

    node.fail = {"lvs": 1}
    with pytest.raises(RuntimeError):
        node.m.tick()
    node.vg, lvs, node.lvs = False, node.lvs, {}   # lvs says nothing and succeeds when the volume group is not there
    with pytest.raises(RuntimeError, match="volume group"):
        node.m.tick()

    assert node.ganesha == before and len(node.reports) == said
    node.vg, node.lvs = True, lvs
    node.m.tick()
    assert status(node) == {"a": "available"}


def test_a_node_without_any_share_is_not_a_failure(node):
    node.state["share_networks"][0]["status"] = "creating"
    node.m.tick()
    assert [r["share_networks"]["net1"]["status"] for r in node.reports] == ["active"]


def test_a_share_that_does_not_mount_does_not_stop_the_others(node):
    add(node, "a", "available", lv=True)
    add(node, "b", "available", lv=True)
    node.m.tick()

    del node.mounted["a"]
    node.fail = {"/dev/vg-cloudx/fs-a": 1}
    node.state["shares"][1]["rules"] = []   # its owner closes b
    node.m.tick()

    assert status(node) == {"a": "error", "b": "available"}
    assert node.ganesha[-1] == ["b"]
    assert "CLIENT" not in (node.m.network.STATE / "net1" / "ganesha.conf").read_text()
    node.m.tick()
    assert status(node) == {"a": "available", "b": "available"} and node.ganesha[-1] == ["a", "b"]


def test_a_share_that_was_not_made_leaves_nothing_and_is_made_again(node):
    add(node, "a")
    add(node, "b")
    node.fail = {"mkfs.ext4 -q -E nodiscard /dev/vg-cloudx/fsnew-a": 2}
    node.m.tick()
    node.m.tick()
    assert status(node) == {"a": "error", "b": "available"} and node.ganesha[-1] == ["b"] and "fs-a" not in node.lvs
    assert "tried again" in node.state["shares"][0]["status_reason"] and "vg-cloudx" not in node.state["shares"][0]["status_reason"]
    node.m.tick()
    assert status(node) == {"a": "available", "b": "available"} and sorted(node.lvs) == ["fs-a", "fs-b", "fsp-a", "fsp-b"]


def test_an_extension_goes_on_where_it_stopped(node):
    add(node, "a", "available", lv=True)
    node.m.tick()
    node.state["shares"][0].update(size_gb=3, status="extending")
    node.fail = {"resize2fs": 1}
    node.m.tick()
    assert status(node) == {"a": "error"} and node.lvs["fs-a"]["mb"] == 3072

    node.m.tick()   # the disk is larger already, the file system is not
    assert status(node) == {"a": "available"} and node.fs["fs-a"] == 3072
    assert [c[0] for c in node.calls if c[0] in ("lvextend", "resize2fs")] == ["lvextend", "resize2fs", "resize2fs"]


def test_a_report_that_was_lost_is_made_again(node):
    add(node, "a", "creating", lv=True)
    node.m.tick()
    assert status(node) == {"a": "available"}


def test_an_older_api_is_waited_for(node):
    add(node, "a", "available", lv=True)
    del node.state["snapshots"]
    with pytest.raises(RuntimeError, match="older"):
        node.m.tick()
    assert node.ganesha == [] and node.reports == []


def test_a_share_that_cannot_grow_stays_as_it_was_and_says_why(node):
    s = add(node, "a", "available", lv=True)
    node.m.tick()
    before = list(node.ganesha)
    s.update(size_gb=900, status="extending")
    node.m.tick()
    assert (s["status"], s["size_gb"]) == ("available", 1) and "no room" in s["status_reason"]
    calls = len(node.calls)
    node.m.tick()
    assert node.ganesha == before and "no room" in s["status_reason"]   # its clients notice nothing, and it is not tried again
    assert not [c for c in node.calls[calls:] if c[0] == "lvextend"]


def test_the_pid_of_another_program_is_not_ganesha(tmp_path):
    m = importlib.import_module("services.file_store_worker.app.main")
    (tmp_path / "ganesha.pid").write_text(f"{os.getpid()}\n")   # left from before a reboot, in use again by something else
    assert m.network.pid_of(tmp_path) is None


# --- snapshots and what comes from them

def test_a_snapshot_has_room_of_its_own(node):
    add(node, "a", size=2)
    node.m.tick()
    x = snap(node, "x", "a", size=2)
    node.m.tick()
    assert x["status"] == "available"
    assert node.lvs["fss-x"]["pool"] == "fsp-a" and node.lvs["fsp-a"]["mb"] == 4096
    snap(node, "y", "a", size=2)
    node.m.tick()
    assert node.lvs["fsp-a"]["mb"] == 6144

    x["status"] = "deleting"
    node.m.tick()
    assert [i["id"] for i in node.state["snapshots"]] == ["y"] and "fss-x" not in node.lvs
    snap(node, "z", "a", size=2)
    node.m.tick()
    assert node.lvs["fsp-a"]["mb"] == 6144   # in the room that x left


def test_a_share_of_before_gets_its_first_snapshot_while_it_is_in_use(node):
    add(node, "a", "available", lv=True)
    node.m.tick()
    before = list(node.ganesha)
    x = snap(node, "x", "a")
    node.m.tick()
    assert x["status"] == "available" and sorted(node.lvs) == ["fs-a", "fsp-a", "fss-x", "fsx-a"]
    assert node.ganesha == before and node.lvs["fs-a"]["pool"] == "fsp-a"
    node.state["snapshots"].clear()
    node.state["shares"][0]["status"] = "deleting"
    node.m.tick()
    assert node.lvs == {} and node.state["shares"] == []


def test_a_snapshot_without_room_is_an_error_and_not_made_later(node):
    add(node, "a", size=60)
    node.m.tick()
    x = snap(node, "x", "a", size=60)
    node.m.tick()
    assert x["status"] == "error" and node.state["shares"][0]["status"] == "available"
    node.room *= 9
    node.m.tick()
    assert x["status"] == "error" and "fss-x" not in node.lvs


def test_a_share_with_snapshots_that_cannot_grow_takes_nothing(node):
    s = add(node, "a", size=2)
    node.m.tick()
    snap(node, "x", "a", size=2)
    node.m.tick()
    before = {n: dict(d) for n, d in node.lvs.items()}
    s.update(status="extending", size_gb=900)
    node.m.tick()
    node.m.tick()
    assert (s["status"], s["size_gb"]) == ("available", 2) and "no room" in s["status_reason"] and node.lvs == before


def test_the_metadata_of_a_pool_grows_with_it(node):
    s = add(node, "a", size=2)
    node.m.tick()
    small = node.lvs["fsp-a"]["meta"]
    s.update(status="extending", size_gb=60)
    node.fail = {"--poolmetadatasize +": 1}
    node.m.tick()
    assert s["status"] == "error" and node.lvs["fsp-a"]["meta"] == small
    node.m.tick()   # the data has its size already
    assert s["status"] == "available" and node.lvs["fsp-a"]["meta"] == node.m.disks.meta_mb(60 * 1024)


def test_a_share_from_a_snapshot_has_an_identity_of_its_own(node):
    add(node, "a")
    node.m.tick()
    snap(node, "x", "a")
    node.m.tick()
    add(node, "b", size=3, snapshot_id="x")
    node.m.tick()
    assert status(node) == {"a": "available", "b": "available"} and node.fs["fs-b"] == 3072
    did = [c[0] for c in node.calls if c[-1] == "/dev/vg-cloudx/fsnew-b"]
    assert did == ["e2image", "e2fsck", "tune2fs", "resize2fs"]


def test_a_long_copy_does_not_hold_up_the_others(node, monkeypatch):
    monkeypatch.setattr(node.m, "PATIENCE", 0.05)
    add(node, "a")
    node.m.tick()
    snap(node, "x", "a")
    node.m.tick()
    node.wait = threading.Event()
    add(node, "b", snapshot_id="x")
    add(node, "c")
    node.m.tick()
    assert status(node) == {"a": "available", "b": "creating", "c": "available"}
    node.state["shares"][0]["rules"] = []
    node.m.tick()
    assert status(node)["b"] == "creating" and sum(c[0] == "e2image" for c in node.calls) == 1
    job = node.m._jobs["b"]
    node.wait.set()
    job.result(5)
    node.m.tick()
    assert status(node)["b"] == "available" and node.ganesha[-1] == ["a", "b", "c"]


# --- going back, and smaller

def revert(node, s, x, task):
    s.update(status="reverting", revert_to=x, task=task)


def test_going_back_takes_the_share_away_for_a_moment(node):
    s = add(node, "a")
    add(node, "b")
    node.m.tick()
    snap(node, "x", "a")
    node.m.tick()
    n = len(node.ganesha)
    revert(node, s, "x", "t1")
    node.m.tick()
    assert s["status"] == "available" and node.ganesha[n:] == [["b"], ["a", "b"]]
    assert node.lvs["fs-a"]["tags"] == ["cx_t1"] and "fss-x" in node.lvs and "fsold-a" not in node.lvs
    n = len(node.calls)
    node.m.tick()
    assert not [c for c in node.calls[n:] if c[0].startswith("lv") and c[0] != "lvs"]   # once
    revert(node, s, "x", "t2")
    node.m.tick()
    assert node.lvs["fs-a"]["tags"] == ["cx_t2"] and s["status"] == "available"


@pytest.mark.parametrize("stop, tags", [("-n fsnew-a", []), ("lvrename vg-cloudx fs-a fsold-a", []), ("lvrename vg-cloudx fsnew-a fs-a", ["cx_t1"]), ("lvremove -y -q /dev/vg-cloudx/fsold-a", ["cx_t1"])])
def test_a_worker_that_dies_while_it_goes_back(node, stop, tags):
    s = add(node, "a")
    node.m.tick()
    snap(node, "x", "a")
    node.m.tick()
    revert(node, s, "x", "t1")
    real = node.run

    def die(cmd, **kw):
        if stop in " ".join(cmd):
            node.dead = True
        if getattr(node, "dead", False):
            raise KeyboardInterrupt
        return real(cmd, **kw)
    node.m.disks.run = node.m.network.run = die
    with pytest.raises(KeyboardInterrupt):
        node.m.tick()
    node.m.disks.run = node.m.network.run = real   # it starts again
    node.m._jobs.clear(), node.m.network._applied.clear(), node.m.network._held.clear()
    assert s["status"] == "reverting"
    node.m.tick()
    assert s["status"] == "available" and node.lvs["fs-a"]["tags"] == ["cx_t1"] and node.ganesha[-1] == ["a"]
    assert sorted(node.lvs) == ["fs-a", "fsp-a", "fss-x"] and not node.held


def test_a_failure_while_going_back_leaves_the_share_as_it_was(node):
    s = add(node, "a")
    node.m.tick()
    snap(node, "x", "a")
    node.m.tick()
    revert(node, s, "x", "t1")
    node.fail = {"-n fsnew-a": 9}
    node.m.tick()
    assert s["status"] == "available" and "not put back" in s["status_reason"] and node.ganesha[-1] == ["a"]
    n = len(node.ganesha)
    node.m.tick()
    assert len(node.ganesha) == n   # not taken away again every round


def test_a_smaller_share(node):
    s = add(node, "a", size=4)
    node.m.tick()
    s.update(status="shrinking", size_gb=2)
    node.m.tick()
    assert s["status"] == "available" and node.lvs["fs-a"]["mb"] == node.fs["fs-a"] == 2048 and node.ganesha[-2:] == [[], ["a"]]


def test_files_that_do_not_fit_keep_their_room(node):
    s = add(node, "a", size=4)
    node.m.tick()
    node.files_mb = 3000
    s.update(status="shrinking", size_gb=2)
    node.m.tick()
    assert (s["status"], s["size_gb"]) == ("available", 4) and "do not fit" in s["status_reason"] and node.lvs["fs-a"]["mb"] == 4096
    assert node.ganesha[-1] == ["a"]


def test_a_disk_that_was_not_cut_has_its_whole_file_system_again(node):
    s = add(node, "a", size=4)
    node.m.tick()
    node.fail = {"lvreduce": 1}
    s.update(status="shrinking", size_gb=2)
    node.m.tick()
    assert (s["status"], s["size_gb"], node.fs["fs-a"]) == ("available", 4, 4096)


def test_a_damaged_file_system_is_not_served(node, monkeypatch):
    s = add(node, "a", size=4)
    add(node, "b")
    node.m.tick()
    monkeypatch.setattr(node, "do_e2fsck", lambda cmd, line: node.bad("UNEXPECTED INCONSISTENCY", 4), raising=False)
    s.update(status="shrinking", size_gb=2)
    node.m.tick()
    assert s["status"] == "error" and "operator" in s["status_reason"] and node.ganesha[-1] == ["b"]


def test_clients_wait_while_their_share_is_away(node, monkeypatch):
    s = add(node, "a", size=4)
    node.m.tick()
    monkeypatch.setattr(node.m, "PATIENCE", 0.05)
    go, check = threading.Event(), node.m.disks.check
    monkeypatch.setattr(node.m.disks, "check", lambda name: go.wait(5) and check(name))
    s.update(status="shrinking", size_gb=2)
    node.m.tick()
    assert node.held and s["status"] == "shrinking"
    node.m.tick()
    assert node.held   # for as long as it takes
    go.set()
    node.m._jobs["a"].result(5)
    node.m.tick()
    assert s["status"] == "available" and not node.held and node.errors == 0
    s["status"] = "deleting"   # then they are told that it is gone
    node.m.tick()
    assert node.errors == 1 and not node.held


# --- disks

def test_a_disk_that_vanished_is_not_replaced_by_an_empty_one(node):
    s = add(node, "a")
    node.m.tick()
    node.lvs.clear(), node.mounted.clear()
    for st in ("available", "extending", "error"):
        s.update(status=st, status_reason=None)
        node.m.tick()
        assert node.lvs == {} and s["status"] == "error" and "not on the storage node" in s["status_reason"]


def test_deleting_takes_one_round(node):
    s = add(node, "a")
    add(node, "b")
    node.m.tick()
    s["status"] = "deleting"
    node.m.tick()
    assert status(node) == {"b": "available"} and sorted(node.lvs) == ["fs-b", "fsp-b"]


def test_a_mount_of_before_gets_the_safe_options_without_being_away(node):
    add(node, "a", "available", lv=True)
    node.m.tick()
    assert node.mounted["a"] == "rw,remount,nosuid,nodev,noexec" and not [c for c in node.calls if c[0] == "umount"]


def test_what_a_worker_of_before_left_unfinished_is_made_anew(node):
    add(node, "a", "error", lv=True, ready=False)
    node.mounted.clear()
    node.fs.clear()   # its mkfs failed
    node.m.tick()
    assert status(node) == {"a": "available"} and node.lvs["fs-a"]["pool"] == "fsp-a"


def test_how_much_is_used_is_said_when_it_changes(node, monkeypatch):
    add(node, "a")
    node.m.tick()
    assert node.reports[-1]["shares"]["a"]["used_bytes"] == 4096
    n = len(node.reports)
    node.m._usage["a"] = (-1e9, 4096)
    node.m.tick()
    assert len(node.reports) == n
    node.m._usage["a"] = (-1e9, 1)
    node.m.tick()
    assert node.reports[-1]["shares"] == {"a": {"used_bytes": 4096}}


# --- the network

def test_a_share_network_that_failed_is_tried_again(node, monkeypatch):
    n = node.state["share_networks"][0]
    n["status"] = "creating"
    broken = [True]
    monkeypatch.setattr(node.m.network, "ensure_netns", lambda n: broken and (_ for _ in ()).throw(RuntimeError("ovs-vsctl failed: x")))
    node.m.tick()
    assert n["status"] == "error" and "ovs-vsctl" in n["status_reason"]
    broken.clear()
    node.m.tick()
    assert n["status"] == "active"


def test_the_namespace_is_only_set_up_when_it_is_not_in_place(monkeypatch):
    m = importlib.reload(importlib.import_module("services.file_store_worker.app.network"))
    n = {"id": "12345678-x", "ip": "10.0.0.9", "prefix": 24, "mac": "FA:16:3e:00:00:01", "port_name": "port-1", "gateway": "10.0.0.1"}
    link = '[{"address":"fa:16:3e:00:00:01","flags":["UP"],"addr_info":[{"local":"10.0.0.9","prefixlen":24}]}]'
    calls, there = [], [link]

    def run(cmd, **kw):
        calls.append(cmd[0])
        return SimpleNamespace(returncode=0, stdout=there[0] if "-j" in cmd else "", stderr="")
    monkeypatch.setattr(m, "run", run)
    monkeypatch.setattr(m, "sh", lambda *cmd, **kw: calls.append(cmd[0]) or "")
    m.ensure_netns(n)
    assert "ovs-vsctl" in calls
    calls.clear()
    m.ensure_netns(n)
    assert calls == ["ip"]
    there[0] = "[{}]"   # Open vSwitch was restarted
    m.ensure_netns(n)
    assert "ovs-vsctl" in calls


def test_a_large_log_starts_again(node):
    add(node, "a")
    node.m.tick()
    f = node.m.network.STATE / "net1" / "ganesha.log"
    f.write_text("x" * (node.m.network.LOG_MAX + 1))
    node.state["shares"][0]["rules"] = []
    node.m.tick()
    assert f.stat().st_size < 1000 and (f.parent / "ganesha.log.1").stat().st_size > node.m.network.LOG_MAX and status(node) == {"a": "available"}


def test_a_client_is_remembered_once(node):
    add(node, "a")
    d = node.m.network.recovery({"id": "net1"})
    for x in ("v4old/node0/one", "v4old/node0/two", "v4recov/node0/one", "v4recov/node0/long/er", "v4old/node0/long/er"):
        (d / x).mkdir(parents=True)
    node.m.tick()   # ganesha starts after one that died while it was waiting for its clients
    left = sorted(str(p.relative_to(d)) for p in d.glob("*/node0/*"))
    assert left == ["v4old/node0/long", "v4old/node0/two", "v4recov/node0/long", "v4recov/node0/one"]
