"""A node's cache of downloaded images, so a volume made from an image does not download it again.

`<dir>/<id>.img` is the image as image-api stores it, `<dir>/<id>.key` the checksum of the image record it was
downloaded for (a record with another checksum downloads it again), `<dir>/<id>.lock` the lock of that image: held
exclusively while it is downloaded, shared while it is used. After a download the images used longest ago are dropped
until the cache is under its size; one in use (its lock is held) is never dropped. An image larger than the whole cache,
an id that is not a plain name, and a size of 0 bypass the cache: the image goes to a temporary file, removed after use.

A download is checked against the record's checksum when that is a SHA-256 (image-api records one for every image).
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import logging
import os
import re
import secrets
import tempfile
from typing import BinaryIO, Callable, Iterator

log = logging.getLogger(__name__)

SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")

Fetch = Callable[[BinaryIO], None]   # writes the image's bytes to the file it is given


class _Hashing:
    """A file wrapper that hashes what is written through it."""

    def __init__(self, fh: BinaryIO):
        self.fh, self.sha = fh, hashlib.sha256()

    def write(self, data: bytes) -> int:
        self.sha.update(data)
        return self.fh.write(data)


def _download(fetch: Fetch, path: str, checksum: str) -> None:
    with open(path, "wb") as fh:
        hashing = _Hashing(fh)
        fetch(hashing)
    if SHA256.match(checksum or "") and hashing.sha.hexdigest() != checksum:
        os.unlink(path)
        raise RuntimeError(f"the downloaded image does not match its checksum ({hashing.sha.hexdigest()} != {checksum})")


class ImageCache:
    def __init__(self, directory: str, max_bytes: int):
        self.dir, self.max = directory, max(int(max_bytes), 0)

    def _paths(self, image_id: str) -> tuple[str, str, str]:
        base = os.path.join(self.dir, image_id)
        return f"{base}.img", f"{base}.key", f"{base}.lock"

    def _cacheable(self, image: dict) -> bool:
        return self.max > 0 and bool(SAFE_ID.match(str(image.get("id", "")))) and int(image.get("size") or 0) <= self.max

    @contextlib.contextmanager
    def open(self, image: dict, fetch: Fetch) -> Iterator[str]:
        """The path of a local copy of `image` (a record with id, size and checksum), valid inside the block."""
        checksum = image.get("checksum") or ""
        if not self._cacheable(image):
            fd, path = tempfile.mkstemp(prefix=".img-")
            os.close(fd)
            try:
                _download(fetch, path, checksum)
                yield path
            finally:
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(path)
            return
        os.makedirs(self.dir, mode=0o700, exist_ok=True)
        img, key, lock = self._paths(image["id"])
        with open(lock, "a") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
            try:
                if os.path.exists(img) and _read(key) == checksum:
                    os.utime(img)
                    log.info("Image %s from the node cache", image["id"])
                else:
                    part = f"{img}.part-{secrets.token_hex(4)}"
                    try:
                        _download(fetch, part, checksum)
                    except BaseException:
                        with contextlib.suppress(FileNotFoundError):
                            os.unlink(part)
                        raise
                    os.replace(part, img)
                    with open(key, "w") as fh:
                        fh.write(checksum)
                    log.info("Image %s downloaded into the node cache", image["id"])
                fcntl.flock(lock_fh, fcntl.LOCK_SH)   # others may read it now; nobody may drop it
                self._evict(keep=image["id"])
                yield img
            finally:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)

    def _entries(self) -> list[tuple[str, os.stat_result]]:
        found = []
        with contextlib.suppress(FileNotFoundError):
            for name in os.listdir(self.dir):
                if name.endswith(".img"):
                    with contextlib.suppress(FileNotFoundError):
                        found.append((name[:-4], os.stat(os.path.join(self.dir, name))))
        return found

    def _drop(self, image_id: str) -> bool:
        """Remove a cached image unless someone holds its lock."""
        img, key, lock = self._paths(image_id)
        with open(lock, "a") as lock_fh:
            try:
                fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            try:
                for path in (img, key):
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(path)
            finally:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
        return True

    def _evict(self, keep: str) -> None:
        entries = self._entries()
        total = sum(st.st_size for _, st in entries)
        for image_id, st in sorted(entries, key=lambda e: e[1].st_mtime):
            if total <= self.max:
                break
            if image_id != keep and self._drop(image_id):
                total -= st.st_size
                log.info("Image %s dropped from the node cache (over %d bytes)", image_id, self.max)

    def forget(self, gone: Callable[[str], bool]) -> list[str]:
        """Drop the cached images `gone` says no longer exist; the ids dropped."""
        dropped = []
        for image_id, _ in self._entries():
            if gone(image_id) and self._drop(image_id):
                dropped.append(image_id)
        return sorted(dropped)


def _read(path: str) -> str | None:
    try:
        with open(path) as fh:
            return fh.read()
    except FileNotFoundError:
        return None
