"""Volumes and shares of a container on its node, with a pretended node: what is mounted, mapped and running there."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.container_worker.app import main as w
from services.container_worker.app import mounts as m
from tests.container.test_worker_loop import node  # noqa: F401

CID = "11111111-2222-3333-4444-555555555555"
VID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
LV = f"vol-{VID.replace('-', '')[:24]}"
VOLUME = {"volume_id": VID, "path": "/data", "read_only": False}
SHARE = {"share_id": "sh1", "source": "10.0.0.50:/sh1", "path": "/photos", "read_only": True}


class Machine:
    """The commands of a node, as far as mounts.py uses them."""

    def __init__(self, tmp_path):
        self.state, self.cmds, self.mounts, self.fs, self.holder = tmp_path, [], {}, {}, None
        self.maps, self.sessions, self.fail, self.api, self.stdin = {}, {}, {}, [], []
        self.volume = {"id": VID, "path": f"/dev/vg/{LV}", "backend": "lvm", "host": "node1", "used_by": "container", "filesystem": None,
                       "encryption_key_id": None, "size_gb": 1}

    def run(self, cmd, check=True, timeout=60, input=None):
        if input is not None:
            self.stdin.append(input)
        line = " ".join(map(str, cmd))
        self.cmds.append(line)
        out, code = "", 0
        for part, left in list(self.fail.items()):
            if part in line and left:
                self.fail[part] -= 1
                return SimpleNamespace(returncode=32, stdout="", stderr="it does not work")
        if cmd[0] == "blkid":
            out = self.fs.get(cmd[-1], "")
            code = 0 if out else 2
        elif cmd[0] == "mkfs.ext4":
            self.fs[cmd[-1]] = "ext4"
        elif cmd[0] == "mount" or cmd[0] == "nsenter":
            self.mounts[cmd[-1]] = cmd[-2]
        elif cmd[0] == "umount":
            if self.mounts.pop(cmd[-1], None):   # what was in it is on the volume
                for d in Path(cmd[-1]).iterdir():
                    d.rmdir()
        elif "showmapped" in cmd:
            out = m.json.dumps([{"name": n, "device": d} for n, d in self.maps.items()])
        elif cmd[0] == "rbd" and "map" in cmd:
            self.maps[cmd[-1].split("/")[1]] = out = "/dev/rbd0"
        elif cmd[0] == "rbd" and "unmap" in cmd:
            self.maps.clear()
        elif cmd[:2] == ["docker", "inspect"]:
            code, out = (0, "77" if "Pid" in line else self.holder) if self.holder else (1, "")
        elif cmd[:2] in (["docker", "run"], ["docker", "start"]):
            self.holder = "true"
        elif cmd[:3] == ["docker", "rm", "-f"]:
            self.holder = None
        return SimpleNamespace(returncode=code, stdout=out, stderr="")

    def did(self, what):
        return [c for c in self.cmds if c.startswith(what)]

    def index(self, what):
        return next(i for i, c in enumerate(self.cmds) if what in c)


@pytest.fixture
def box(monkeypatch, tmp_path):
    b = Machine(tmp_path)
    real = Path.read_text

    def read(self, *a, **k):
        return "".join(f"{d} {p} ext4 rw 0 0\n" for p, d in b.mounts.items()) if str(self) == "/proc/mounts" else real(self, *a, **k)
    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(m, "run", b.run)
    monkeypatch.setattr(m, "_readable", lambda dev: None)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)

    def api(method, vid, what, body=None):
        b.api.append(what)
        if what == "formatted":
            b.volume["filesystem"] = "ext4"
        return {"portal": "10.9.9.1:3260", "target_iqn": f"iqn.x:{LV}", "lun": 0} if what == "export-container" else dict(b.volume)
    monkeypatch.setattr(m, "_api", api)
    monkeypatch.setattr(m.iscsi_initiator, "initiator_iqn", lambda: "iqn.me")
    monkeypatch.setattr(m.iscsi_initiator, "login", lambda p, t, n: b.sessions.update({VID: (p, t)}) or "/dev/sdz")
    monkeypatch.setattr(m.iscsi_initiator, "find_session", lambda vid: b.sessions.get(vid))
    monkeypatch.setattr(m.iscsi_initiator, "logout", lambda p, t: b.sessions.clear())
    return b


def ct(*mounts):
    return {"id": CID, "mounts": list(mounts)}


def ensure(b, *mounts):
    return m.ensure(b.state, ct(*mounts), "node1")


def test_a_new_volume_gets_a_filesystem_once(box):
    held = ensure(box, VOLUME)
    where = box.state / CID / f"vol-{VID}"
    assert box.mounts == {str(where): f"/dev/vg/{LV}"} and held[0][0] == f"/dev/vg/{LV}"
    assert "nosuid,nodev" in box.did("mount")[0] and (where / "data").stat().st_mode & 0o777 == 0o777
    assert "formatted" in box.api and m.docker_args(box.state, ct(VOLUME)) == ["--mount", f"type=bind,source={where}/data,target=/data"]
    ensure(box, VOLUME)
    box.mounts.clear()   # a reboot
    ensure(box, VOLUME)
    assert len(box.did("mkfs.ext4")) == 1 and len(box.did("mount")) == 2
    assert box.api.count("formatted") == 1


@pytest.mark.parametrize("change, fs, words", [({"filesystem": "ext4"}, "", "should hold data"), ({"used_by": "server"}, "", "should hold data"),
                                               ({}, "xfs", "holds xfs"), ({}, "dos", "holds dos")])
def test_data_is_never_overwritten(box, change, fs, words):
    box.volume.update(change)
    box.fs[box.volume["path"]] = fs
    with pytest.raises(RuntimeError, match=words) as e:
        ensure(box, VOLUME)
    assert not isinstance(e.value, m.NotYet) and not box.did("mkfs.ext4") and not box.mounts


def test_a_device_that_does_not_answer_is_not_blank(box, monkeypatch):
    def broken(dev):
        raise m.NotYet("cannot be read")
    monkeypatch.setattr(m, "_readable", broken)
    with pytest.raises(m.NotYet):
        ensure(box, VOLUME)
    assert not box.did("blkid") and not box.did("mkfs.ext4")


def test_a_filesystem_that_block_store_has_not_heard_of(box):
    box.fs[box.volume["path"]] = "ext4"
    ensure(box, VOLUME)
    assert "formatted" in box.api and not box.did("mkfs.ext4")


def test_a_volume_of_another_node(box):
    box.volume["host"] = "st1"
    ensure(box, VOLUME)
    assert list(box.mounts.values()) == ["/dev/sdz"]
    m.release(box.state, CID)
    assert not box.mounts and not box.sessions and box.api[-1] == "unexport-container"
    assert list((box.state / CID).iterdir()) == []


def test_a_ceph_volume_with_a_key(box, monkeypatch, tmp_path):
    box.volume.update(backend="ceph", host=None, path=f"rbd:volumes/{LV}", encryption_key_id="k1")
    monkeypatch.setattr(m.key_client, "fetch_passphrase", lambda k: "secret-words")
    ensure(box, VOLUME)
    assert box.did("rbd")[-1].endswith(f"map volumes/{LV}") and box.did("cryptsetup open")[0].endswith(f"/dev/rbd0 ct-{VID}")
    assert box.stdin == ["secret-words"] and "secret-words" not in " ".join(box.cmds)
    assert list(box.mounts.values()) == [f"/dev/mapper/ct-{VID}"]
    m.release(box.state, CID)
    assert not box.maps and not box.mounts


def test_what_was_connected_before_an_error_is_let_go_of(box):
    box.volume["host"] = "st1"
    box.fs["/dev/sdz"] = "xfs"
    with pytest.raises(RuntimeError):
        ensure(box, VOLUME)
    assert box.sessions and m.left(box.state) == {CID}
    m.release(box.state, CID)
    assert not box.sessions and m.left(box.state) == set()


def test_a_volume_that_is_still_in_use_is_not_given_back(box):
    ensure(box, VOLUME)
    box.fail["umount"] = 99
    with pytest.raises(m.NotYet):
        m.release(box.state, CID)
    assert m.left(box.state) == {CID}
    box.fail.clear()
    m.release(box.state, CID)
    assert m.left(box.state) == set()


def test_a_share_is_mounted_in_the_network_of_the_container(box):
    m.hold_network(box.state, ct(SHARE))
    ensure(box, SHARE)
    cmd = box.did("nsenter")[0]
    assert cmd.startswith("nsenter -t 77 -n -u mount -t nfs4") and ",ro" in cmd and cmd.endswith(f"10.0.0.50:/sh1 {box.state}/{CID}/fs-sh1")
    assert m.docker_args(box.state, ct(SHARE)) == ["--mount", f"type=bind,source={box.state}/{CID}/fs-sh1,target=/photos,readonly"]
    m.release(box.state, CID)
    assert box.index("umount") < box.index("docker rm -f") and box.holder is None


def test_a_share_waits_until_it_is_let_in(box):
    m.hold_network(box.state, ct(SHARE))
    box.fail["nsenter"] = 3
    ensure(box, SHARE)
    assert len(box.did("nsenter")) == 4 and box.mounts


def test_a_share_that_never_answers_is_tried_later(box, monkeypatch):
    now = iter(range(0, 10000, 20))
    monkeypatch.setattr(m.time, "monotonic", lambda: next(now))
    m.hold_network(box.state, ct(SHARE))
    box.fail["nsenter"] = 99
    with pytest.raises(m.NotYet, match="sh1"):
        ensure(box, SHARE)


def test_a_new_network_gets_its_shares_mounted_again(box):
    m.hold_network(box.state, ct(SHARE))
    ensure(box, SHARE)
    m.hold_network(box.state, ct(SHARE))
    assert box.mounts
    box.holder = "false"
    m.hold_network(box.state, ct(SHARE))
    assert not box.mounts and box.did("docker start")


def test_limits_of_the_volume_type(monkeypatch, tmp_path):
    group = tmp_path / "system.slice/docker-1.scope"
    group.mkdir(parents=True)
    monkeypatch.setattr(m, "CGROUPS", tmp_path)
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: "0::/system.slice/docker-1.scope\n" if str(self) == "/proc/5/cgroup" else real(self, *a, **k))
    monkeypatch.setattr(m.os, "stat", lambda p: SimpleNamespace(st_rdev=m.os.makedev(253, 7)))
    m.limit("5", [("/dev/x", {"id": "v", "max_iops": 100, "max_throughput": 2})])
    assert (group / "io.max").read_text() == "253:7 riops=100 wiops=100 rbps=2097152 wbps=2097152"


# --- in the loop of the worker ---

@pytest.fixture
def loop(node, monkeypatch):  # noqa: F811
    monkeypatch.setattr(w, "_again", {})
    n = node
    n.steps, n.error, n.left = [], None, set()

    def ensure(state, c, host):
        n.steps.append("ensure")
        if n.error and c["mounts"]:
            raise n.error
        return []
    monkeypatch.setattr(w.mounts, "ensure", ensure)
    monkeypatch.setattr(w.mounts, "release", lambda state, cid: n.steps.append(f"release {cid}") or n.left.discard(cid))
    monkeypatch.setattr(w.mounts, "left", lambda state: set(n.left))
    return n


def test_storage_that_does_not_answer_yet_is_tried_again(loop):
    loop.add("a", mounts=[VOLUME])
    loop.error = m.NotYet("storage away")
    loop.tick(3)
    assert loop.steps.count("ensure") == 1 and loop.want["a"]["status"] == "error" and not loop.did("docker create")
    loop.error = None
    loop.time += w.TRY_AGAIN + 1
    loop.tick(4)
    assert loop.did("docker create") and loop.want["a"]["status"] == "running"


def test_a_volume_that_cannot_be_used_waits_for_the_user(loop):
    loop.add("a", mounts=[VOLUME])
    loop.error = RuntimeError("holds xfs")
    loop.tick(2)
    loop.time += 1000
    loop.tick(3)
    assert loop.steps.count("ensure") == 1


def test_a_deleted_container_lets_go_before_the_api_hears_it(loop):
    loop.add("a", mounts=[VOLUME])
    loop.tick(3)
    loop.want["a"]["want"] = "deleting"
    loop.tick(3)
    assert "release a" in loop.steps and "a" not in loop.want


def test_mounts_of_a_container_that_the_api_does_not_know(loop):
    loop.left = {CID, "not-ours"}
    loop.tick(2)
    assert loop.steps == [f"release {CID}"] and not loop.did("docker stop")
