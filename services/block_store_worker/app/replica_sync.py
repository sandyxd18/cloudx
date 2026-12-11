"""Incremental sync of a volume replica, and what a failover or a disable does with the replica.

A sync reads a point-in-time source (a snapshot of the volume) and the replica, hashes every 4 MiB chunk of both (sha256)
and writes only the chunks that differ, each checked against the hash of the first read. No state is kept between syncs:
a sync that failed half way is mended by the next one. The source is read twice (hashes, then the chunks to send); the
replica once.

Replicas:
- LVM: the LV rep-<volume id> on the node of the replica. While chunks are written a thick snapshot repgood-<volume id>
  keeps the replica as the last good sync left it (sized from the bytes to write); it is dropped when the sync ends well
  and kept when it fails, so a failover can go back to it (lvconvert --merge).
- Ceph: the image rep-<volume id>, written through `rbd import-diff` from a stream this module makes; the safe point is
  the RBD snapshot rep-<volume id>@repgood (rollback at failover).
- NFS: the raw file rep-<volume id>.raw on the share, without a safe point; a failover converts it to the volume's qcow2.
"""
from __future__ import annotations

import hashlib
import math
import os
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Iterable, Iterator

from shared.proc import run

from .drivers import ceph, lvm, nfs

CHUNK = 4 * 1024 * 1024
MIB = 1024 * 1024
DEV = "/dev"
SAFE_POINT_SLACK = 1.1      # a thick LVM snapshot needs a little more room than the bytes written to its origin
SAFE_POINT_EXTRA_MIB = 32
RBD_SAFE_POINT = "repgood"


class ReplicationError(Exception):
    pass


def digest(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def chunk_hashes(chunks: Iterable[bytes]) -> list[bytes]:
    return [digest(c) for c in chunks]


def read_exactly(stream, size: int) -> Iterator[bytes]:
    """`size` bytes of a stream in chunks of CHUNK (the last one shorter)."""
    left = size
    while left > 0:
        want = min(CHUNK, left)
        parts, got = [], 0
        while got < want:
            part = stream.read(want - got)
            if not part:
                raise ReplicationError(f"read fewer bytes than the {size} expected")
            parts.append(part)
            got += len(part)
        left -= want
        yield b"".join(parts)


def chunk_count(size: int) -> int:
    return (size + CHUNK - 1) // CHUNK


def chunk_len(size: int, index: int) -> int:
    return min(CHUNK, size - index * CHUNK)


# ── sources ───────────────────────────────────────────────────────────────────

class Source:
    """A point-in-time image of the volume; chunks() reads it from the start each time."""
    size: int

    def chunks(self) -> Iterator[bytes]:
        raise NotImplementedError

    def pick(self, indexes: list[int]) -> Iterator[tuple[int, bytes]]:
        """(index, chunk) for the chunks asked for, in order. A stream is read through to them."""
        want = set(indexes)
        for i, data in enumerate(self.chunks()):
            if i in want:
                yield i, data


class FileSource(Source):
    """An LVM snapshot device, or a file."""

    def __init__(self, path: str, size: int | None = None):
        self.path = path
        self.size = size if size is not None else size_of(path)

    def chunks(self) -> Iterator[bytes]:
        with open(self.path, "rb") as f:
            yield from read_exactly(f, self.size)

    def pick(self, indexes: list[int]) -> Iterator[tuple[int, bytes]]:
        """A device or a file seeks to the chunks asked for."""
        with open(self.path, "rb") as f:
            for i in sorted(indexes):
                f.seek(i * CHUNK)
                yield i, next(read_exactly(f, chunk_len(self.size, i)))


class CommandSource(Source):
    """The standard output of a command, e.g. `rbd export pool/image@snap -`."""

    def __init__(self, cmd: list[str], size: int):
        self.cmd, self.size = cmd, size

    def chunks(self) -> Iterator[bytes]:
        proc = subprocess.Popen(self.cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            yield from read_exactly(proc.stdout, self.size)
        finally:
            done = proc.stdout.read(1) == b""   # all read: the command must end well
            if not done:
                proc.kill()
            proc.stdout.close()
            err = proc.stderr.read().decode(errors="replace").strip()
            code = proc.wait()
        if done and code != 0:
            raise ReplicationError(f"{self.cmd[0]} exited with {code}: {err}")


def size_of(path: str) -> int:
    """Size of a block device or a file."""
    with open(path, "rb") as f:
        return f.seek(0, os.SEEK_END)


# ── replicas ──────────────────────────────────────────────────────────────────

class Replica:
    """The engine's view of a replica: start() makes it ready for `size` bytes and (unless full) hashes it, hashes() hands
    the hashes over, begin() announces the writes, then write() per chunk and commit(), or abort() on any failure."""

    def start(self, size: int, full: bool) -> None:
        raise NotImplementedError

    def hashes(self) -> list[bytes]:
        raise NotImplementedError

    def begin(self, count: int, nbytes: int) -> None:
        raise NotImplementedError

    def write(self, offset: int, data: bytes) -> None:
        raise NotImplementedError

    def commit(self) -> None:
        raise NotImplementedError

    def abort(self) -> None:
        pass


class LocalReplica(Replica):
    """A replica this worker reaches itself: it is hashed in a thread while the engine hashes the source."""

    def __init__(self):
        self._thread = None
        self._result: list[bytes] | BaseException | None = None

    def prepare(self, size: int) -> None:
        raise NotImplementedError

    def read_chunks(self, size: int) -> Iterator[bytes]:
        raise NotImplementedError

    def start(self, size: int, full: bool) -> None:
        def work():
            try:
                self.prepare(size)
                self._result = [] if full else chunk_hashes(self.read_chunks(size))
            except BaseException as exc:   # handed to hashes()
                self._result = exc

        self._thread = threading.Thread(target=work, name="replica-hash", daemon=True)
        self._thread.start()

    def hashes(self) -> list[bytes]:
        self._thread.join()
        if isinstance(self._result, BaseException):
            raise self._result
        return self._result


class FileReplica(LocalReplica):
    """A raw file (NFS)."""

    def __init__(self, path: str):
        super().__init__()
        self.path = path
        self._f = None

    def prepare(self, size: int) -> None:
        if not os.path.exists(self.path) or size_of(self.path) < size:
            with open(self.path, "ab") as f:
                f.truncate(size)

    def read_chunks(self, size: int) -> Iterator[bytes]:
        with open(self.path, "rb") as f:
            yield from read_exactly(f, size)

    def begin(self, count: int, nbytes: int) -> None:
        self._f = open(self.path, "r+b") if count else None

    def write(self, offset: int, data: bytes) -> None:
        self._f.seek(offset)
        self._f.write(data)

    def commit(self) -> None:
        if self._f:
            self._f.flush()
            os.fsync(self._f.fileno())
            self._f.close()
            self._f = None

    def abort(self) -> None:
        if self._f:
            self._f.close()
            self._f = None


def lvm_names(volume_id: str) -> tuple[str, str]:
    return f"rep-{volume_id}", f"repgood-{volume_id}"


class LvmReplica(FileReplica):
    """The LV rep-<volume id> of this node's VG, with the safe point repgood-<volume id> while it is written."""

    def __init__(self, volume_id: str):
        self.name, self.safe = lvm_names(volume_id)
        self.vg = lvm.vg_name()
        super().__init__(f"{DEV}/{self.vg}/{self.name}")

    def prepare(self, size: int) -> None:
        mib = f"{math.ceil(size / MIB)}m"
        if not lvm.exists(self.name):
            lvm._run(["lvcreate", "-y", "-W", "y", "-Z", "y", "-L", mib, "-n", self.name, self.vg] + lvm.LVM_CONTAINER_CFG)
        elif size_of(self.path) < size:
            lvm._run(["lvextend", "-L", mib, f"{self.vg}/{self.name}"] + lvm.LVM_CONTAINER_CFG)

    def begin(self, count: int, nbytes: int) -> None:
        if count:
            room = f"{math.ceil(nbytes * SAFE_POINT_SLACK / MIB) + SAFE_POINT_EXTRA_MIB}m"
            if lvm.exists(self.safe):   # an earlier sync failed: it still holds the last good one; make room for these writes
                lvm._run(["lvextend", "-L", f"+{room}", f"{self.vg}/{self.safe}"] + lvm.LVM_CONTAINER_CFG)
            else:
                lvm._run(["lvcreate", "-s", "-y", "-L", room, "-n", self.safe, f"{self.vg}/{self.name}"] + lvm.LVM_CONTAINER_CFG)
        super().begin(count, nbytes)

    def commit(self) -> None:
        super().commit()
        if lvm.exists(self.safe):
            lvm._run(["lvremove", "-f", f"{self.vg}/{self.safe}"] + lvm.LVM_CONTAINER_CFG)


class RbdReplica(LocalReplica):
    """The image rep-<volume id> in the Ceph pool, written with `rbd import-diff`; the safe point is its snapshot repgood."""

    def __init__(self, volume_id: str):
        super().__init__()
        self.name = f"rep-{volume_id}"
        self.spec = f"{ceph.pool()}/{self.name}"
        self._proc = None

    def prepare(self, size: int) -> None:
        mib = f"{math.ceil(size / MIB)}M"
        if not ceph.exists(self.name):
            ceph._rbd("create", self.spec, "--size", mib, "--image-feature", "layering,exclusive-lock")
        elif ceph.size_bytes(self.name) < size:
            ceph._rbd("resize", self.spec, "--size", mib)

    def read_chunks(self, size: int) -> Iterator[bytes]:
        return CommandSource(ceph.rbd_cmd("export", self.spec, "-"), size).chunks()

    def _has_safe_point(self) -> bool:
        return any(s.get("name") == RBD_SAFE_POINT for s in ceph._rbd_json("snap", "ls", self.spec) or [])

    def begin(self, count: int, nbytes: int) -> None:
        if not count:
            return
        if not self._has_safe_point():
            ceph._rbd("snap", "create", f"{self.spec}@{RBD_SAFE_POINT}")
        self._proc = subprocess.Popen(ceph.rbd_cmd("import-diff", "-", self.spec), stdin=subprocess.PIPE,
                                      stderr=subprocess.PIPE)
        self._proc.stdin.write(b"rbd diff v1\n" + b"s" + struct.pack("<Q", ceph.size_bytes(self.name)))

    def write(self, offset: int, data: bytes) -> None:
        self._proc.stdin.write(b"w" + struct.pack("<QQ", offset, len(data)))
        self._proc.stdin.write(data)

    def commit(self) -> None:
        if self._proc:
            self._proc.stdin.write(b"e")
            self._proc.stdin.close()
            err = self._proc.stderr.read().decode(errors="replace").strip()
            if self._proc.wait() != 0:
                raise ReplicationError(f"rbd import-diff failed: {err}")
            self._proc = None
        if self._has_safe_point():
            ceph._rbd("snap", "rm", f"{self.spec}@{RBD_SAFE_POINT}")

    def abort(self) -> None:
        if self._proc:
            self._proc.kill()
            self._proc.wait()
            self._proc = None


def nfs_replica_path(volume_id: str) -> str:
    return str(Path(nfs.STORAGE_NFS_DIR) / f"rep-{volume_id}.raw")


def local_replica(backend: str, volume_id: str) -> LocalReplica:
    if backend == "lvm":
        return LvmReplica(volume_id)
    if backend == "ceph":
        return RbdReplica(volume_id)
    return FileReplica(nfs_replica_path(volume_id))


# ── the sync ──────────────────────────────────────────────────────────────────

def sync(source: Source, replica: Replica, full: bool = False) -> int:
    """Bring the replica to the source; the number of bytes written."""
    size = source.size
    replica.start(size, full)
    try:
        ours = chunk_hashes(source.chunks())
        theirs = replica.hashes()
        todo = [i for i in range(len(ours)) if full or i >= len(theirs) or theirs[i] != ours[i]]
        nbytes = sum(chunk_len(size, i) for i in todo)
        replica.begin(len(todo), nbytes)
        for i, data in source.pick(todo) if todo else ():
            if digest(data) != ours[i]:
                raise ReplicationError(f"the source changed between two reads (chunk {i})")
            replica.write(i * CHUNK, data)
        replica.commit()
        return nbytes
    except BaseException:
        replica.abort()
        raise


# ── failover and delete ───────────────────────────────────────────────────────

def _aside(name: str) -> str:
    return f"old-{name}-{time.strftime('%Y%m%d%H%M%S')}"


def promote(backend: str, volume_id: str, final: str, rollback: bool) -> tuple[str, str | None]:
    """Turn the replica into the volume named `final`; (its path, the name an earlier volume of that name was set aside to).
    `rollback` first takes the replica back to its safe point (a sync failed)."""
    aside = None
    if backend == "lvm":
        vg = lvm.vg_name()
        rep, safe = lvm_names(volume_id)
        if not lvm.exists(rep):
            raise ReplicationError(f"the replica {vg}/{rep} is not on this node")
        if lvm.exists(safe):
            if rollback:
                lvm._run(["lvconvert", "--merge", f"{vg}/{safe}"] + lvm.LVM_CONTAINER_CFG, timeout=None)
            else:
                lvm._run(["lvremove", "-f", f"{vg}/{safe}"] + lvm.LVM_CONTAINER_CFG)
        if lvm.exists(final):
            aside = _aside(final)
            lvm._run(["lvrename", vg, final, aside])
        lvm._run(["lvrename", vg, rep, final])
        return f"/dev/{vg}/{final}", aside
    if backend == "ceph":
        pool, rep = ceph.pool(), f"rep-{volume_id}"
        if not ceph.exists(rep):
            raise ReplicationError(f"the replica {pool}/{rep} is not in the pool")
        if rollback and any(s.get("name") == RBD_SAFE_POINT for s in ceph._rbd_json("snap", "ls", f"{pool}/{rep}") or []):
            ceph._rbd("snap", "rollback", f"{pool}/{rep}@{RBD_SAFE_POINT}", timeout=None)
        ceph._rbd("snap", "purge", f"{pool}/{rep}")
        if ceph.exists(final):
            aside = _aside(final)
            ceph._rbd("rename", f"{pool}/{final}", f"{pool}/{aside}")
        ceph._rbd("rename", f"{pool}/{rep}", f"{pool}/{final}")
        return f"rbd:{pool}/{final}", aside
    raw = nfs_replica_path(volume_id)
    if not os.path.exists(raw):
        raise ReplicationError(f"the replica {raw} is not on the share")
    target = Path(nfs.STORAGE_NFS_DIR) / f"{final}.qcow2"
    if target.exists():
        aside = _aside(final)
        target.rename(target.with_name(f"{aside}.qcow2"))
    run(["qemu-img", "convert", "-f", "raw", "-O", "qcow2", raw, str(target)], timeout=None)   # -f raw: never probe guest bytes
    os.unlink(raw)
    return str(target), aside


def delete_replica(backend: str, volume_id: str) -> None:
    """Remove the replica and its safe point, where they exist."""
    if backend == "lvm":
        vg = lvm.vg_name()
        for name in reversed(lvm_names(volume_id)):   # the snapshot before its origin
            if lvm.exists(name):
                lvm._run(["lvremove", "-f", f"{vg}/{name}"] + lvm.LVM_CONTAINER_CFG)
    elif backend == "ceph":
        rep = f"rep-{volume_id}"
        if ceph.exists(rep):
            ceph._rbd("snap", "purge", f"{ceph.pool()}/{rep}")
            ceph._rbd("rm", f"{ceph.pool()}/{rep}")
    else:
        raw = nfs_replica_path(volume_id)
        if os.path.exists(raw):
            os.unlink(raw)
