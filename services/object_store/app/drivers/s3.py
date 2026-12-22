"""
S3-compatible object-store driver.

Supports MinIO, AWS S3, Ceph RGW, Cloudflare R2, and any S3-compatible API.
"""
from __future__ import annotations

from typing import BinaryIO, Iterator

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from .base import CHUNK, ObjectStoreDriver

PART_SIZE = 16 * CHUNK   # an upload holds one part in memory; 5 GiB is 320 parts, S3 allows 10000


def _code(exc: ClientError) -> str | None:
    return exc.response.get("Error", {}).get("Code")


def _part(body: BinaryIO) -> bytes:
    """The next PART_SIZE bytes of `body`, less only at its end."""
    out = bytearray()
    while len(out) < PART_SIZE and (chunk := body.read(PART_SIZE - len(out))):
        out += chunk
    return bytes(out)


class S3Driver(ObjectStoreDriver):
    name = "s3"

    def __init__(self, config: dict) -> None:
        self.region = config.get("region", "us-east-1")
        style = config.get("addressing_style")
        self._client = boto3.client(
            "s3",
            endpoint_url=config["endpoint_url"],
            aws_access_key_id=config["access_key"],
            aws_secret_access_key=config["secret_key"],
            region_name=self.region,
            use_ssl=config.get("use_ssl", True),
            config=Config(signature_version=config.get("signature_version", "s3v4"), max_pool_connections=50,
                          **({"s3": {"addressing_style": style}} if style else {})),
        )

    # ── Bucket ────────────────────────────────────────────────────────────────

    def create_bucket(self, bucket_name: str) -> None:
        try:
            self._client.head_bucket(Bucket=bucket_name)
        except ClientError as exc:
            if _code(exc) not in {"404", "NoSuchBucket"}:
                raise
            kwargs = {"Bucket": bucket_name}
            if self.region != "us-east-1":
                kwargs["CreateBucketConfiguration"] = {"LocationConstraint": self.region}
            self._client.create_bucket(**kwargs)

    def delete_bucket(self, bucket_name: str) -> None:
        try:
            self._client.delete_bucket(Bucket=bucket_name)
        except ClientError as exc:
            if _code(exc) not in {"404", "NoSuchBucket"}:
                raise

    # ── Object ────────────────────────────────────────────────────────────────

    def put_object(self, bucket_name: str, key: str, body: BinaryIO) -> None:
        first = _part(body)
        if len(first) < PART_SIZE:
            self._client.put_object(Bucket=bucket_name, Key=key, Body=first)
            return
        where = {"Bucket": bucket_name, "Key": key}
        where["UploadId"] = self._client.create_multipart_upload(**where)["UploadId"]
        try:
            parts, data = [], first
            while data:
                done = self._client.upload_part(**where, PartNumber=len(parts) + 1, Body=data)
                parts.append({"ETag": done["ETag"], "PartNumber": len(parts) + 1})
                data = _part(body)
            self._client.complete_multipart_upload(**where, MultipartUpload={"Parts": parts})
        except BaseException:
            self._client.abort_multipart_upload(**where)
            raise

    def open_object(self, bucket_name: str, key: str, start: int | None = None, end: int | None = None) -> Iterator[bytes]:
        part = {} if start is None else {"Range": f"bytes={start}-{'' if end is None else end}"}
        try:
            body = self._client.get_object(Bucket=bucket_name, Key=key, **part)["Body"]
        except ClientError as exc:
            if _code(exc) in {"404", "NoSuchKey", "NoSuchBucket"}:
                raise FileNotFoundError(f"s3://{bucket_name}/{key}") from exc
            raise
        return self._read(body)

    @staticmethod
    def _read(body) -> Iterator[bytes]:
        try:
            yield from body.iter_chunks(CHUNK)
        finally:
            body.close()

    def delete_object(self, bucket_name: str, key: str) -> None:
        try:
            self._client.delete_object(Bucket=bucket_name, Key=key)
        except ClientError as exc:
            if _code(exc) not in {"404", "NoSuchKey", "NoSuchBucket"}:
                raise
