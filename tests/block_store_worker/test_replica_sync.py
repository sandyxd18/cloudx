"""The incremental sync of a replica: both sides hash every 4 MiB chunk, only the chunks that differ are written, each
checked against its hash. LVM and Ceph replicas keep a safe point (a snapshot of the replica as the last good sync left
it) while chunks are written; a failover after a failed sync goes back to it. A replica on NFS is a raw file."""
import hashlib
import json
import struct

import pytest

from services.block_store_worker.app import replica_sync as rs

C = rs.CHUNK


def image(n_chunks, tail=0, fill=b"a"):
    return fill * (n_chunks * C + tail)


class Recorder(rs.LocalReplica):
    """A file replica that records what the engine asks of it."""

    def __init__(self, path):
        super().__init__()
        self.inner = rs.FileReplica(path)
        self.calls = []

    def prepare(self, size):
        self.calls.append(("prepare", size))
        self.inner.prepare(size)

    def read_chunks(self, size):
        return self.inner.read_chunks(size)

    def begin(self, count, nbytes):
        self.calls.append(("begin", count, nbytes))
        self.inner.begin(count, nbytes)

    def write(self, offset, data):
        self.calls.append(("write", offset, len(data)))
        self.inner.write(offset, data)

    def commit(self):
        self.calls.append(("commit",))
        self.inner.commit()

    def abort(self):
        self.calls.append(("abort",))
        self.inner.abort()


def source_file(tmp_path, data, name="src"):
    p = tmp_path / name
    p.write_bytes(data)
    return rs.FileSource(str(p))


def test_the_first_sync_writes_everything_and_the_replica_equals_the_source(tmp_path):
    data = image(3, tail=1000)
    replica = Recorder(str(tmp_path / "rep.raw"))
    sent = rs.sync(source_file(tmp_path, data), replica, full=True)
    assert sent == len(data)
    assert (tmp_path / "rep.raw").read_bytes() == data
    assert ("begin", 4, len(data)) in replica.calls


def test_a_second_sync_sends_only_the_chunks_that_changed(tmp_path):
    data = bytearray(image(4))
    rs.sync(source_file(tmp_path, bytes(data)), rs.FileReplica(str(tmp_path / "rep.raw")), full=True)
    data[C + 5] = ord("z")            # chunk 1
    data[3 * C + C - 1] = ord("z")    # chunk 3
    replica = Recorder(str(tmp_path / "rep.raw"))
    sent = rs.sync(source_file(tmp_path, bytes(data), "src2"), replica)
    assert sent == 2 * C
    assert [c for c in replica.calls if c[0] == "write"] == [("write", C, C), ("write", 3 * C, C)]
    assert (tmp_path / "rep.raw").read_bytes() == bytes(data)


def test_nothing_changed_sends_nothing_but_still_commits(tmp_path):
    data = image(2)
    rs.sync(source_file(tmp_path, data), rs.FileReplica(str(tmp_path / "rep.raw")), full=True)
    replica = Recorder(str(tmp_path / "rep.raw"))
    assert rs.sync(source_file(tmp_path, data, "again"), replica) == 0
    assert ("begin", 0, 0) in replica.calls and ("commit",) in replica.calls


def test_full_writes_every_chunk_even_when_equal(tmp_path):
    data = image(2)
    rs.sync(source_file(tmp_path, data), rs.FileReplica(str(tmp_path / "rep.raw")), full=True)
    replica = Recorder(str(tmp_path / "rep.raw"))
    assert rs.sync(source_file(tmp_path, data, "again"), replica, full=True) == len(data)


def test_a_grown_volume_grows_the_replica(tmp_path):
    rs.sync(source_file(tmp_path, image(1)), rs.FileReplica(str(tmp_path / "rep.raw")), full=True)
    data = image(1) + image(1, fill=b"b")
    assert rs.sync(source_file(tmp_path, data, "big"), rs.FileReplica(str(tmp_path / "rep.raw"))) == C
    assert (tmp_path / "rep.raw").read_bytes() == data


def test_a_failure_while_writing_aborts_without_commit(tmp_path):
    class Broken(Recorder):
        def write(self, offset, data):
            raise OSError("disk gone")

    replica = Broken(str(tmp_path / "rep.raw"))
    with pytest.raises(OSError):
        rs.sync(source_file(tmp_path, image(2)), replica, full=True)
    assert ("abort",) in replica.calls and ("commit",) not in replica.calls


def test_a_source_that_reads_differently_the_second_time_is_an_error(tmp_path):
    class Shifty(rs.Source):
        size = 2 * C
        reads = 0

        def chunks(self):
            self.reads += 1
            yield image(1, fill=b"a" if self.reads == 1 else b"b")
            yield image(1)

    replica = Recorder(str(tmp_path / "rep.raw"))
    with pytest.raises(rs.ReplicationError, match="changed"):
        rs.sync(Shifty(), replica, full=True)
    assert ("abort",) in replica.calls


def test_a_short_source_is_an_error(tmp_path):
    p = tmp_path / "short"
    p.write_bytes(image(1))
    src = rs.FileSource(str(p), size=2 * C)
    with pytest.raises(rs.ReplicationError, match="fewer"):
        list(src.chunks())


def test_a_command_source_streams_its_output_and_checks_its_exit(tmp_path):
    p = tmp_path / "img"
    p.write_bytes(image(1, tail=10))
    src = rs.CommandSource(["cat", str(p)], C + 10)
    assert b"".join(src.chunks()) == image(1, tail=10)
    with pytest.raises(rs.ReplicationError):
        list(rs.CommandSource(["sh", "-c", f"cat {p}; exit 3"], C + 10).chunks())


# ── LVM replica: rep-<id> and its safe point repgood-<id> ────────────────────

@pytest.fixture
def lvm_env(monkeypatch, tmp_path):
    lvs = {}
    cmds = []
    monkeypatch.setattr(rs.lvm, "vg_name", lambda: "vg")
    monkeypatch.setattr(rs.lvm, "exists", lambda name: name in lvs)
    monkeypatch.setattr(rs, "DEV", str(tmp_path))
    (tmp_path / "vg").mkdir()

    def run(cmd, **kw):
        cmds.append(cmd)
        if cmd[0] == "lvcreate":
            name = cmd[cmd.index("-n") + 1]
            lvs[name] = cmd
            if "-s" not in cmd:
                mib = int(cmd[cmd.index("-L") + 1].rstrip("m"))
                (tmp_path / "vg" / name).write_bytes(b"\0" * (mib * 1024 * 1024))
        elif cmd[0] == "lvremove":
            lvs.pop(cmd[-1 - len(rs.lvm.LVM_CONTAINER_CFG)].split("/")[-1], None)
        elif cmd[0] == "lvrename":
            lvs[cmd[3]] = lvs.pop(cmd[2])
        return ""

    monkeypatch.setattr(rs.lvm, "_run", run)
    return lvs, cmds


def test_an_lvm_replica_is_made_then_a_safe_point_covers_the_writes(lvm_env, tmp_path):
    lvs, cmds = lvm_env
    rep = rs.LvmReplica("v1")
    rs.sync(source_file(tmp_path, image(1)), rep, full=True)
    assert "rep-v1" in lvs and "repgood-v1" not in lvs   # dropped after the good sync
    made = [c for c in cmds if c[0] == "lvcreate"]
    assert made[0][made[0].index("-L") + 1] == "4m" and made[1][:2] == ["lvcreate", "-s"]
    snap_mib = int(made[1][made[1].index("-L") + 1].rstrip("m"))
    assert snap_mib >= 4 * 1.1 and "vg/rep-v1" in made[1]


def test_a_failed_lvm_sync_keeps_the_safe_point_and_the_next_one_grows_it(lvm_env, tmp_path):
    lvs, cmds = lvm_env

    class Broken(rs.LvmReplica):
        def write(self, offset, data):
            raise OSError("gone")

    with pytest.raises(OSError):
        rs.sync(source_file(tmp_path, image(1)), Broken("v1"), full=True)
    assert "repgood-v1" in lvs
    cmds.clear()
    rs.sync(source_file(tmp_path, image(1), "again"), rs.LvmReplica("v1"), full=True)
    assert any(c[0] == "lvextend" and "vg/repgood-v1" in c for c in cmds)
    assert "repgood-v1" not in lvs


def test_lvm_promote_rolls_back_to_the_safe_point_and_sets_an_old_copy_aside(lvm_env):
    lvs, cmds = lvm_env
    lvs.update({"rep-v1": [], "repgood-v1": [], "vol-v1": []})
    path, aside = rs.promote("lvm", "v1", "vol-v1", rollback=True)
    assert path == "/dev/vg/vol-v1" and aside.startswith("old-vol-v1-")
    assert any(c[:2] == ["lvconvert", "--merge"] and "vg/repgood-v1" in c for c in cmds)
    assert aside in lvs and "vol-v1" in lvs and "rep-v1" not in lvs


def test_lvm_promote_of_a_synced_replica_needs_no_rollback(lvm_env):
    lvs, cmds = lvm_env
    lvs.update({"rep-v1": []})
    assert rs.promote("lvm", "v1", "vol-v1", rollback=False) == ("/dev/vg/vol-v1", None)
    assert not any(c[0] == "lvconvert" for c in cmds)


def test_lvm_replica_delete_takes_the_safe_point_too(lvm_env):
    lvs, cmds = lvm_env
    lvs.update({"rep-v1": [], "repgood-v1": []})
    rs.delete_replica("lvm", "v1")
    assert lvs == {}


# ── Ceph replica: written through rbd import-diff ────────────────────────────

@pytest.fixture
def ceph_env(monkeypatch, tmp_path):
    images, cmds, snaps = {}, [], set()
    monkeypatch.setattr(rs.ceph, "pool", lambda: "volumes")
    monkeypatch.setattr(rs.ceph, "exists", lambda name: name in images)
    monkeypatch.setattr(rs.ceph, "size_bytes", lambda name: images[name])
    stream = tmp_path / "diff"

    def rbd(*args, timeout=300):
        cmds.append(list(args))
        if args[0] == "create":
            images[args[1].split("/")[1]] = int(args[3].rstrip("M")) * 1024 * 1024
        elif args[0] == "resize":
            images[args[1].split("/")[1]] = int(args[3].rstrip("M")) * 1024 * 1024
        elif args[0] == "rename":
            images[args[2].split("/")[1]] = images.pop(args[1].split("/")[1])
        elif args[:2] == ("snap", "create"):
            snaps.add(args[2])
        elif args[:2] == ("snap", "rm"):
            snaps.discard(args[2])
        elif args[:2] == ("snap", "ls"):
            return json.dumps([{"name": s.split("@")[1]} for s in snaps if s.startswith(args[2] + "@")])
        return ""

    def rbd_cmd(*args):
        if args[0] == "import-diff":
            return ["sh", "-c", f"cat > {stream}"]
        if args[0] == "export":
            return ["sh", "-c", f"head -c {images[args[1].split('/')[1]]} /dev/zero"]
        raise AssertionError(args)

    monkeypatch.setattr(rs.ceph, "_rbd", rbd)
    monkeypatch.setattr(rs.ceph, "rbd_cmd", rbd_cmd)
    return images, cmds, stream


def test_a_ceph_replica_gets_an_rbd_diff_stream_of_the_changed_chunks(ceph_env, tmp_path):
    images, cmds, stream = ceph_env
    data = image(1) + b"\0" * C
    sent = rs.sync(source_file(tmp_path, data), rs.RbdReplica("v1"))
    assert sent == C   # the second chunk is zeros, like the new image
    body = stream.read_bytes()
    assert body.startswith(b"rbd diff v1\n")
    rest = body[len(b"rbd diff v1\n"):]
    assert rest[:9] == b"s" + struct.pack("<Q", 2 * C)
    assert rest[9:26] == b"w" + struct.pack("<QQ", 0, C) and rest[26:26 + C] == image(1)
    assert rest[26 + C:] == b"e"
    assert ["snap", "create", "volumes/rep-v1@repgood"] in cmds
    assert ["snap", "rm", "volumes/rep-v1@repgood"] in cmds


def test_ceph_promote_rolls_back_then_renames(ceph_env, monkeypatch):
    images, cmds, _ = ceph_env
    images.update({"rep-v1": C})
    monkeypatch.setattr(rs.ceph, "_rbd_json", lambda *a: [{"name": "repgood"}] if a[:2] == ("snap", "ls") else {})
    path, aside = rs.promote("ceph", "v1", "vol-v1", rollback=True)
    assert path == "rbd:volumes/vol-v1" and aside is None
    assert ["snap", "rollback", "volumes/rep-v1@repgood"] in cmds
    assert ["snap", "purge", "volumes/rep-v1"] in cmds and "vol-v1" in images


# ── NFS replica: a raw file, turned into the volume's qcow2 at failover ──────

def test_nfs_promote_converts_the_raw_replica_as_raw(monkeypatch, tmp_path):
    monkeypatch.setattr(rs.nfs, "STORAGE_NFS_DIR", str(tmp_path))
    (tmp_path / "rep-v1.raw").write_bytes(image(1))
    ran = []
    monkeypatch.setattr(rs, "run", lambda cmd, **kw: ran.append(cmd) or (tmp_path / "vol-v1.qcow2").write_bytes(b"q"))
    path, aside = rs.promote("nfs", "v1", "vol-v1", rollback=False)
    assert path == str(tmp_path / "vol-v1.qcow2") and aside is None
    assert ran[0][:6] == ["qemu-img", "convert", "-f", "raw", "-O", "qcow2"]
    assert not (tmp_path / "rep-v1.raw").exists()


def test_hashes_are_sha256_of_each_chunk():
    assert rs.chunk_hashes([b"x", b"y"]) == [hashlib.sha256(b"x").digest(), hashlib.sha256(b"y").digest()]


def test_a_file_source_reads_only_the_changed_chunks_the_second_time(tmp_path):
    data = bytearray(image(4))
    rs.sync(source_file(tmp_path, bytes(data)), rs.FileReplica(str(tmp_path / "rep.raw")), full=True)
    data[2 * C] = ord("z")
    p = tmp_path / "src2"
    p.write_bytes(bytes(data))

    class Counting(rs.FileSource):
        read_bytes = 0

        def chunks(self):
            for c in super().chunks():
                Counting.read_bytes += len(c)
                yield c

        def pick(self, indexes):
            for i, c in super().pick(indexes):
                Counting.read_bytes += len(c)
                yield i, c

    assert rs.sync(Counting(str(p)), rs.FileReplica(str(tmp_path / "rep.raw"))) == C
    assert Counting.read_bytes == 4 * C + C          # the hashes, then the one chunk that changed
    assert (tmp_path / "rep.raw").read_bytes() == bytes(data)


def test_a_replica_that_grows_has_its_new_part_zeroed(lvm_env, tmp_path, monkeypatch):
    """After the volume grew, the replica grows too; a failover back to the safe point would hand its new part to the volume."""
    lvs, cmds = lvm_env
    grown = []
    monkeypatch.setattr(rs.lvm, "grow", lambda name, size: grown.append((name, size)))
    rs.sync(source_file(tmp_path, image(1)), rs.LvmReplica("v1"), full=True)
    rs.LvmReplica("v1").prepare(2 * C)
    assert grown == [("rep-v1", 2 * C)]
    assert not [c for c in cmds if c[0] == "lvextend"]
