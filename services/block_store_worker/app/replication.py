"""
The replication stream to the LVM of another storage node (protocol 2), over TCP (REPLICATION_PORT, 9870 by default).

1. The sender connects and sends one JSON line: {"v": 2, "volume_id", "size", "full", "nonce", "ts", "mac"}; the mac is an
   HMAC-SHA256 with the internal token over "2|volume_id|size|full|nonce|ts". The receiver accepts only its allowed peers,
   a timestamp within 60 s and a nonce it has not seen.
2. The receiver makes its replica ready for `size` bytes (the LV rep-<volume id>) and answers "H", a little-endian uint32 n
   and the n sha256 digests of its 4 MiB chunks (none when `full`).
3. The sender answers "P", uint32 count and uint64 bytes, then `count` records: uint64 offset, uint32 length, the sha256
   of the data, the data. The receiver checks every record before writing it.
4. The receiver commits (fsync, safe point dropped) and answers "OK", or "ERROR: <reason>" at any step.

The data is not encrypted (the HMAC authenticates the header); the storage network is taken to be trusted.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import re
import secrets
import socket
import struct
import threading
import time
from collections import deque
from typing import Any, Callable

from . import replica_sync as rs
from .replica_sync import ReplicationError

log = logging.getLogger(__name__)

VERSION = 2
VOLUME_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
RECORD = struct.Struct("<QI32s")
PLAN = struct.Struct("<IQ")
TIMEOUT = 600.0   # a side may hash a whole volume before it answers

_nonce_cache: deque[str] = deque(maxlen=256)
_nonce_lock = threading.Lock()

__all__ = ["ReplicationError", "RemoteReplica", "serve"]


def _mac(token: str, volume_id: str, size: int, full: bool, nonce: str, ts: float) -> str:
    msg = f"{VERSION}|{volume_id}|{size}|{int(full)}|{nonce}|{ts}"
    return hmac.new(token.encode(), msg.encode(), hashlib.sha256).hexdigest()


def _read(f, n: int) -> bytes:
    data = f.read(n)
    if len(data) != n:
        raise ReplicationError("the stream ended early")
    return data


# ── receiver ──────────────────────────────────────────────────────────────────

def serve(port: int, token: str, allowed_peer: Callable[[str], bool],
          replica_for: Callable[[str], Any] | None = None, conn_timeout: float = TIMEOUT) -> socket.socket:
    """Accept replication streams in a daemon thread; each is written to replica_for(volume_id) (an LVM replica)."""
    replica_for = replica_for or rs.LvmReplica
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("0.0.0.0", port))
    srv.listen(5)
    log.info("Replication server listening on port %d", port)

    def loop():
        while srv.fileno() != -1:
            try:
                srv.settimeout(1.0)
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                if srv.fileno() == -1:
                    break
                time.sleep(0.1)
                continue
            if not allowed_peer(addr[0]):
                log.warning("Replication connection from disallowed peer %s", addr[0])
                conn.close()
                continue
            threading.Thread(target=_handle_peer, args=(conn, addr[0], token, replica_for, conn_timeout), daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()
    return srv


def _check_header(header: dict, token: str) -> str:
    """The volume id of a good header; ReplicationError with the reason otherwise."""
    if header.get("v") != VERSION:
        raise ReplicationError(f"unsupported protocol version {header.get('v')!r}")
    volume_id, size, full = header.get("volume_id"), header.get("size"), header.get("full")
    nonce, ts, mac = header.get("nonce"), header.get("ts"), header.get("mac")
    if not isinstance(volume_id, str) or not VOLUME_ID.match(volume_id):
        raise ReplicationError("invalid volume_id")
    if type(size) is not int or size <= 0:
        raise ReplicationError("invalid size")
    if type(full) is not bool:
        raise ReplicationError("invalid full")
    if type(ts) not in (int, float) or not math.isfinite(ts) or abs(time.time() - ts) > 60:
        raise ReplicationError("expired or invalid timestamp")
    if not isinstance(nonce, str) or not isinstance(mac, str):
        raise ReplicationError("invalid header fields")
    if not hmac.compare_digest(mac, _mac(token, volume_id, size, full, nonce, ts)):
        raise ReplicationError("invalid mac")
    with _nonce_lock:
        if nonce in _nonce_cache:
            raise ReplicationError("replayed nonce")
        _nonce_cache.append(nonce)
    return volume_id


def _handle_peer(conn: socket.socket, peer: str, token: str, replica_for, conn_timeout: float) -> None:
    conn.settimeout(conn_timeout)
    replica = None
    with conn, conn.makefile("rb") as f:
        try:
            line = f.readline(4096)
            if not line:
                return
            try:
                header = json.loads(line)
            except ValueError:
                raise ReplicationError("invalid header") from None
            volume_id = _check_header(header if isinstance(header, dict) else {}, token)
            size, full = header["size"], header["full"]
            replica = replica_for(volume_id)
            replica.start(size, full)
            hashes = replica.hashes()
            conn.sendall(b"H" + struct.pack("<I", len(hashes)) + b"".join(hashes))

            if _read(f, 1) != b"P":
                raise ReplicationError("expected the plan")
            count, nbytes = PLAN.unpack(_read(f, PLAN.size))
            if count > rs.chunk_count(size) or nbytes > size:
                raise ReplicationError("the plan does not fit the replica")
            replica.begin(count, nbytes)
            for _ in range(count):
                offset, length, sha = RECORD.unpack(_read(f, RECORD.size))
                if offset % rs.CHUNK or length > rs.CHUNK or offset + length > size:
                    raise ReplicationError(f"a chunk outside the replica (offset {offset}, length {length})")
                data = _read(f, length)
                if rs.digest(data) != sha:
                    raise ReplicationError(f"the hash of the chunk at {offset} does not match its data")
                replica.write(offset, data)
            replica.commit()
            replica = None
            conn.sendall(b"OK\n")
        except Exception as exc:
            reason = str(exc) if isinstance(exc, ReplicationError) else "transfer failed"
            log.error("Replication from %s: %s", peer, exc, exc_info=not isinstance(exc, ReplicationError))
            if replica is not None:
                replica.abort()
            try:
                conn.sendall(f"ERROR: {reason}\n".encode())
                _drain(conn)
            except OSError:   # the sender is gone
                pass


def _drain(conn: socket.socket, seconds: float = 2.0, limit: int = 64 * rs.CHUNK) -> None:
    """Read what the sender still sends for a moment, so that closing does not reset the connection before it has read
    the reason (unread input makes the kernel answer with a reset)."""
    conn.shutdown(socket.SHUT_WR)
    conn.settimeout(seconds)
    got = 0
    try:
        while got < limit:
            data = conn.recv(1024 * 1024)
            if not data:
                return
            got += len(data)
    except OSError:
        pass


# ── sender ────────────────────────────────────────────────────────────────────

class RemoteReplica(rs.Replica):
    """The replica on the LVM of another node, reached over protocol 2."""

    def __init__(self, host: str, port: int, token: str, volume_id: str, timeout: float = TIMEOUT):
        if not VOLUME_ID.match(volume_id or ""):
            raise ValueError(f"invalid volume_id: {volume_id}")
        self.host, self.port, self.token, self.volume_id, self.timeout = host, port, token, volume_id, timeout
        self._sock = self._f = None

    def _refused(self, exc: Exception | None = None) -> ReplicationError:
        reason = ""
        try:
            reason = self._f.readline(4096).decode(errors="replace").strip() if self._f else ""
        except OSError:
            pass
        return ReplicationError(f"the receiver on {self.host} refused: {reason or exc or 'connection closed'}")

    def start(self, size: int, full: bool) -> None:
        nonce, ts = secrets.token_hex(16), time.time()
        header = {"v": VERSION, "volume_id": self.volume_id, "size": size, "full": full, "nonce": nonce, "ts": ts,
                  "mac": _mac(self.token, self.volume_id, size, full, nonce, ts)}
        try:
            self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            self._f = self._sock.makefile("rb")
            self._sock.sendall((json.dumps(header) + "\n").encode())
        except OSError as exc:
            raise ReplicationError(f"cannot reach the receiver on {self.host}:{self.port}: {exc}") from exc

    def hashes(self) -> list[bytes]:
        try:
            first = self._f.read(1)
            if first != b"H":
                reason = (first + self._f.readline(4096)).decode(errors="replace").strip()
                raise ReplicationError(f"the receiver on {self.host} refused: {reason or 'connection closed'}")
            n = struct.unpack("<I", _read(self._f, 4))[0]
            raw = _read(self._f, 32 * n)
        except OSError as exc:
            raise ReplicationError(f"the receiver on {self.host} did not answer: {exc}") from exc
        return [raw[i:i + 32] for i in range(0, len(raw), 32)]

    def begin(self, count: int, nbytes: int) -> None:
        try:
            self._sock.sendall(b"P" + PLAN.pack(count, nbytes))
        except OSError as exc:
            raise self._refused(exc) from exc

    def write(self, offset: int, data: bytes) -> None:
        try:
            self._sock.sendall(RECORD.pack(offset, len(data), rs.digest(data)) + data)
        except OSError as exc:
            raise self._refused(exc) from exc

    def commit(self) -> None:
        try:
            answer = self._f.readline(4096).decode(errors="replace").strip()
        except OSError as exc:
            raise ReplicationError(f"no answer from the receiver on {self.host}: {exc}") from exc
        finally:
            self.abort()
        if answer != "OK":
            raise ReplicationError(f"the receiver on {self.host} refused: {answer or 'connection closed'}")

    def abort(self) -> None:
        for thing in (self._f, self._sock):
            try:
                if thing:
                    thing.close()
            except OSError:
                pass
        self._sock = self._f = None
