"""The worker of the NFS shares: what one broken disk, command or export does to the others."""
import importlib
import os
from types import SimpleNamespace

import pytest


class Node:
    """The commands of a storage node, with ganesha as a log that answers."""
    def __init__(self, m):
        self.m, self.lvs, self.mounted, self.fail, self.calls = m, {}, set(), {}, []
        self.vg, self.refuse, self.ganesha, self.deaf = True, [], [], False   # refuse: per reload, the shares it will not export

    def run(self, cmd, check=True, timeout=None, **kw):
        self.calls.append(cmd)
        line = " ".join(cmd)
        rc, out = 0, ""
        for part, times in self.fail.items():
            if part in line and times:
                self.fail[part] -= 1
                return SimpleNamespace(returncode=5, stdout="", stderr="it broke")
        if cmd[0] == "lvs":
            out = "".join(f"  fs-{s} {g:.2f}\n" for s, g in self.lvs.items())
        elif cmd[0] == "vgs":
            out = "  vg-cloudx\n" if self.vg else ""
        elif cmd[0] == "lvcreate":
            self.lvs[cmd[cmd.index("-n") + 1][3:]] = int(cmd[cmd.index("-L") + 1][:-1])
        elif cmd[0] == "lvextend":
            self.lvs[cmd[-1].split("/fs-")[1]] = int(cmd[2][:-1])
        elif cmd[0] == "findmnt":
            rc = 0 if cmd[-1].rsplit("/", 1)[1] in self.mounted else 1
        elif cmd[0] == "mount":
            self.mounted.add(cmd[-1].rsplit("/", 1)[1])
        elif "ganesha.nfsd" in cmd or cmd[:2] == ["kill", "-HUP"]:
            self.answer("ganesha.nfsd" in cmd)
        return SimpleNamespace(returncode=rc, stdout=out, stderr="")

    def answer(self, start):
        d = next(self.m.STATE.iterdir())
        cfg = (d / "ganesha.conf").read_text()
        self.ganesha.append([ln.split('"/')[1][:-2] for ln in cfg.splitlines() if "Pseudo" in ln])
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
    monkeypatch.setattr(m, "MOUNTS", tmp_path / "mnt")
    monkeypatch.setattr(m, "STATE", tmp_path / "state")
    monkeypatch.setattr(m, "VG", "vg-cloudx")
    monkeypatch.setattr(m, "ensure_netns", lambda n: None)
    monkeypatch.setattr(m, "WAIT", 0.2)
    monkeypatch.setattr(m, "SETTLE", 0)
    m._applied.clear()
    monkeypatch.setattr(m, "is_ganesha", lambda pid: True, raising=False)
    n = Node(m)
    monkeypatch.setattr(m, "run", n.run)
    n.state = {"share_networks": [{"id": "net1", "ip": "10.0.0.9", "status": "active"}], "shares": []}
    n.reports = []

    def post(url, json, **kw):
        n.reports.append(json)
        for s in n.state["shares"]:
            s["status"] = json["shares"].get(s["id"], s["status"])
        for x in n.state["share_networks"]:
            x["status"] = json["share_networks"].get(x["id"], x["status"])
        return SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setattr(m.requests, "get", lambda *a, **k: SimpleNamespace(raise_for_status=lambda: None, json=lambda: n.state))
    monkeypatch.setattr(m.requests, "post", post)
    monkeypatch.setattr(m.catalog, "url", lambda s: "http://api")
    return n


def add(node, sid, status="creating", lv=False, number=None, size=1):
    node.state["shares"].append({"id": sid, "share_network_id": "net1", "size_gb": size, "status": status, "export_id": number or len(node.state["shares"]) + 1,
                                 "rules": [{"to": "10.0.0.5/32", "level": "rw"}]})
    if lv:
        node.lvs[sid] = size
        node.mounted.add(sid)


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
    before = list(node.ganesha)
    node.state["share_networks"].append({"id": "net2", "ip": "10.0.0.8", "status": "creating"})

    node.fail = {"lvs": 1}
    with pytest.raises(RuntimeError):
        node.m.tick()
    node.vg, lvs, node.lvs = False, node.lvs, {}   # lvs says nothing and succeeds when the volume group is not there
    with pytest.raises(RuntimeError, match="volume group"):
        node.m.tick()

    assert node.ganesha == before and node.reports == []
    node.vg, node.lvs = True, lvs
    node.m.tick()
    assert status(node) == {"a": "available"}


def test_a_node_without_any_share_is_not_a_failure(node):
    node.state["share_networks"][0]["status"] = "creating"
    node.m.tick()
    assert node.reports == [{"share_networks": {"net1": "active"}, "shares": {}}]


def test_a_share_that_does_not_mount_does_not_stop_the_others(node):
    add(node, "a", "available", lv=True)
    add(node, "b", "available", lv=True)
    node.m.tick()

    node.mounted.discard("a")
    node.fail = {"mount /dev/vg-cloudx/fs-a": 1}
    node.state["shares"][1]["rules"] = []   # its owner closes b
    node.m.tick()

    assert status(node) == {"a": "error", "b": "available"}
    assert node.ganesha[-1] == ["b"]
    assert "CLIENT" not in (node.m.STATE / "net1" / "ganesha.conf").read_text()
    node.m.tick()
    assert status(node) == {"a": "available", "b": "available"} and node.ganesha[-1] == ["a", "b"]


def test_a_share_that_was_not_made_is_an_error_and_the_others_go_on(node):
    add(node, "a")
    add(node, "b")
    node.fail = {"mkfs.ext4 -q /dev/vg-cloudx/fs-a": 1, "mount /dev/vg-cloudx/fs-a": 9}
    node.m.tick()
    node.m.tick()
    assert status(node) == {"a": "error", "b": "available"} and node.ganesha[-1] == ["b"]


def test_an_extension_goes_on_where_it_stopped(node):
    add(node, "a", "available", lv=True)
    node.m.tick()
    node.state["shares"][0].update(size_gb=3, status="extending")
    node.fail = {"resize2fs": 1}
    node.m.tick()
    assert status(node) == {"a": "error"} and node.lvs == {"a": 3}

    node.m.tick()   # the disk is larger already, the file system is not
    assert status(node) == {"a": "available"}
    assert [c[0] for c in node.calls if c[0] in ("lvextend", "resize2fs")] == ["lvextend", "resize2fs", "resize2fs"]


def test_a_report_that_was_lost_is_made_again(node):
    add(node, "a", "creating", lv=True)
    node.m.tick()
    assert status(node) == {"a": "available"}


def test_an_api_without_export_numbers_is_waited_for(node):
    add(node, "a", "available", lv=True)
    del node.state["shares"][0]["export_id"]
    with pytest.raises(RuntimeError, match="older"):
        node.m.tick()
    assert node.ganesha == [] and node.reports == []


def test_a_share_that_cannot_grow_keeps_being_served(node):
    add(node, "a", "available", lv=True)
    node.m.tick()
    before = list(node.ganesha)
    node.state["shares"][0].update(size_gb=900, status="extending")
    node.fail = {"lvextend": 2}   # no room in the volume group
    node.m.tick()
    node.m.tick()
    assert status(node) == {"a": "error"} and node.ganesha == before   # its clients notice nothing

    node.m.tick()
    assert status(node) == {"a": "available"} and node.lvs == {"a": 900}


def test_the_pid_of_another_program_is_not_ganesha(tmp_path):
    m = importlib.import_module("services.file_store_worker.app.main")
    (tmp_path / "ganesha.pid").write_text(f"{os.getpid()}\n")   # left from before a reboot, in use again by something else
    assert m.pid_of(tmp_path) is None
