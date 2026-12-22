"""What a storage backend does for object-store. Names come from object-store itself; what users call their objects stays in the database."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import BinaryIO, Iterator

CHUNK = 1024 * 1024


class ObjectStoreDriver(ABC):
    name: str = ""

    @abstractmethod
    def __init__(self, config: dict) -> None:
        """Raises KeyError for a setting that is missing."""

    @abstractmethod
    def create_bucket(self, bucket_name: str) -> None:
        """Make the bucket; no error when it is there."""

    @abstractmethod
    def delete_bucket(self, bucket_name: str) -> None:
        """Delete the bucket; no error when it is not there."""

    @abstractmethod
    def put_object(self, bucket_name: str, key: str, body: BinaryIO) -> None:
        """Store `body`, read piece by piece: its size is not known, and read(n) may give less than n."""

    @abstractmethod
    def open_object(self, bucket_name: str, key: str, start: int | None = None, end: int | None = None) -> Iterator[bytes]:
        """The content, or its bytes `start` to `end` (both included). FileNotFoundError at once when it is not there."""

    @abstractmethod
    def delete_object(self, bucket_name: str, key: str) -> None:
        """Delete the content; no error when it is not there. Any other failure is raised."""
