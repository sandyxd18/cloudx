"""
Filesystem object-store driver (local disk storage).

Stores objects as plain files on disk under a configurable root directory.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import BinaryIO, Iterator

from .base import CHUNK, ObjectStoreDriver


class PathEscape(ValueError):
    """Bucket or key resolves outside its root."""


class FilesystemDriver(ObjectStoreDriver):
    name = "filesystem"

    def __init__(self, config: dict) -> None:
        self.root = Path(config.get("root", "/var/lib/cloudx/object-store"))
        self.root.mkdir(parents=True, exist_ok=True)

    def _inside(self, base: Path, p: Path) -> Path:
        p = p.resolve()
        if p == base or not p.is_relative_to(base):  # blocks '..', absolute keys and symlink escapes
            raise PathEscape("invalid bucket or object name")
        return p

    def _bucket_path(self, bucket_name: str) -> Path:
        return self._inside(self.root.resolve(), self.root / bucket_name)

    def _object_path(self, bucket_name: str, key: str) -> Path:
        return self._inside(self._bucket_path(bucket_name), self._bucket_path(bucket_name) / key)

    # ── Bucket ────────────────────────────────────────────────────────────────

    def create_bucket(self, bucket_name: str) -> None:
        self._bucket_path(bucket_name).mkdir(parents=True, exist_ok=True)

    def delete_bucket(self, bucket_name: str) -> None:
        bp = self._bucket_path(bucket_name)
        if bp.exists():
            shutil.rmtree(bp)

    # ── Object ────────────────────────────────────────────────────────────────

    def put_object(self, bucket_name: str, key: str, body: BinaryIO) -> None:
        dest = self._object_path(bucket_name, key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as out:
            while chunk := body.read(CHUNK):
                out.write(chunk)
            out.flush()
            os.fsync(out.fileno())

    def open_object(self, bucket_name: str, key: str, start: int | None = None, end: int | None = None) -> Iterator[bytes]:
        path = self._object_path(bucket_name, key)
        if not path.is_file():
            raise FileNotFoundError(f"{bucket_name}/{key}")
        return self._read(open(path, "rb"), start or 0, end)

    @staticmethod
    def _read(f: BinaryIO, start: int, end: int | None) -> Iterator[bytes]:
        with f:
            f.seek(start)
            left = None if end is None else end - start + 1
            while left != 0 and (chunk := f.read(CHUNK if left is None else min(CHUNK, left))):
                if left is not None:
                    left -= len(chunk)
                yield chunk

    def delete_object(self, bucket_name: str, key: str) -> None:
        self._object_path(bucket_name, key).unlink(missing_ok=True)
