"""The replication stream to the LVM of another node (protocol 2): an HMAC header, the receiver answers the hashes of its
replica, the sender sends only the chunks that differ, each with its sha256, and the receiver checks each before writing.
The receiver writes through a replica object (an LVM replica on a node; a file here)."""
import hashlib
import hmac
import json
import secrets
import socket
import struct
import time

import pytest

from services.block_store_worker.app import replica_sync as rs
from services.block_store_worker.app import replication

TOKEN = "s3cret"
C = rs.CHUNK


@pytest.fixture
def receiver(tmp_path):
    made = []

    def replica_for(volume_id):
        rep = rs.FileReplica(str(tmp_path / f"rep-{volume_id}.raw"))
        made.append(volume_id)
        return rep

    srv = replication.serve(0, TOKEN, lambda ip: ip in ("127.0.0.1", "::1"), replica_for=replica_for, conn_timeout=5)
    yield srv.getsockname()[1], tmp_path, made
    srv.close()


def src(tmp_path, data, name="src"):
    p = tmp_path / name
    p.write_bytes(data)
    return rs.FileSource(str(p))


def remote(port, volume_id="v1", token=TOKEN):
    return replication.RemoteReplica("127.0.0.1", port, token, volume_id)


def test_a_full_then_an_incremental_sync_over_tcp(receiver):
    port, tmp, _ = receiver
    data = bytearray(b"a" * (3 * C + 100))
    assert rs.sync(src(tmp, bytes(data)), remote(port), full=True) == len(data)
    assert (tmp / "rep-v1.raw").read_bytes() == bytes(data)
    data[2 * C] = ord("q")
    assert rs.sync(src(tmp, bytes(data), "src2"), remote(port)) == C
    assert (tmp / "rep-v1.raw").read_bytes() == bytes(data)


def test_a_wrong_token_is_refused_before_anything_is_made(receiver):
    port, tmp, made = receiver
    with pytest.raises(rs.ReplicationError, match="refused"):
        rs.sync(src(tmp, b"a" * C), remote(port, token="wrong"), full=True)
    assert made == [] and not (tmp / "rep-v1.raw").exists()


def _header(volume_id="v1", size=C, full=True, token=TOKEN, ts=None, nonce=None, **over):
    nonce = nonce or secrets.token_hex(16)
    ts = time.time() if ts is None else ts
    mac = hmac.new(token.encode(), f"2|{volume_id}|{size}|{int(full)}|{nonce}|{ts}".encode(), hashlib.sha256).hexdigest()
    return {"v": 2, "volume_id": volume_id, "size": size, "full": full, "nonce": nonce, "ts": ts, "mac": mac, **over}


def _talk(port, header, after=b""):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall((json.dumps(header) + "\n").encode())
        f = s.makefile("rb")
        first = f.read(1)
        if first == b"E":
            return (first + f.readline()).decode()
        n = struct.unpack("<I", f.read(4))[0]
        f.read(32 * n)
        try:
            s.sendall(after)
        except (BrokenPipeError, ConnectionResetError):
            return ""
        return f.readline().decode()


@pytest.mark.parametrize("over, words", [
    ({"volume_id": "../etc"}, "volume_id"),
    ({"size": -1}, "size"),
    ({"size": True}, "size"),
    ({"ts": float("nan")}, "timestamp"),
    ({"v": 1}, "version"),
])
def test_bad_headers_are_refused(receiver, over, words):
    port, _, made = receiver
    header = _header()
    header.update(over)
    answer = _talk(port, header)
    assert answer.startswith("ERROR") and words in answer
    assert made == []


def test_an_old_timestamp_and_a_replayed_nonce_are_refused(receiver):
    port, _, _ = receiver
    assert "timestamp" in _talk(port, _header(ts=time.time() - 120))
    h = _header()
    plan = b"P" + struct.pack("<IQ", 0, 0)
    assert _talk(port, h, plan).startswith("OK")
    assert "replayed" in _talk(port, h, plan)


def test_a_chunk_whose_hash_does_not_match_is_not_written(receiver):
    port, tmp, _ = receiver
    data = b"x" * C
    record = struct.pack("<QI", 0, C) + hashlib.sha256(b"y" * C).digest() + data
    answer = _talk(port, _header(), b"P" + struct.pack("<IQ", 1, C) + record)
    assert answer.startswith("ERROR") and "hash" in answer
    assert (tmp / "rep-v1.raw").read_bytes() == b"\0" * C


def test_a_chunk_outside_the_replica_is_refused(receiver):
    port, tmp, _ = receiver
    data = b"x" * C
    record = struct.pack("<QI", 5 * C, C) + hashlib.sha256(data).digest() + data
    answer = _talk(port, _header(), b"P" + struct.pack("<IQ", 1, C) + record)
    assert answer.startswith("ERROR") and "outside" in answer


def test_a_peer_that_is_not_allowed_is_dropped(tmp_path):
    srv = replication.serve(0, TOKEN, lambda ip: False, replica_for=lambda vid: rs.FileReplica(str(tmp_path / "r")),
                            conn_timeout=5)
    try:
        with pytest.raises(rs.ReplicationError):
            rs.sync(src(tmp_path, b"a" * C), remote(srv.getsockname()[1]), full=True)
    finally:
        srv.close()


def test_a_stream_cut_half_way_leaves_the_replica_uncommitted(receiver):
    port, tmp, _ = receiver
    data = b"x" * C
    record = struct.pack("<QI", 0, C) + hashlib.sha256(data).digest() + data[: C // 2]
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall((json.dumps(_header()) + "\n").encode())
        f = s.makefile("rb")
        assert f.read(1) == b"H"
        f.read(4)
        s.sendall(b"P" + struct.pack("<IQ", 1, C) + record)
    time.sleep(0.3)
    assert (tmp / "rep-v1.raw").read_bytes() != data
