"""The bucket of the volume backups, at MinIO or any other S3 store."""
from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger("block-store-worker")
ENDPOINT = os.getenv("MINIO_ENDPOINT", "http://127.0.0.1:9000").rstrip("/")
ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin")
BUCKET = os.getenv("BACKUP_BUCKET", "cloudx-backups")


def _client():
    import boto3
    from botocore.client import Config

    return boto3.client("s3", endpoint_url=ENDPOINT if "://" in ENDPOINT else f"http://{ENDPOINT}", aws_access_key_id=ACCESS_KEY,
                        aws_secret_access_key=SECRET_KEY, region_name="us-east-1", config=Config(signature_version="s3v4"))


def _ask(what):
    from boto3.exceptions import Boto3Error
    from botocore.exceptions import BotoCoreError, ClientError

    try:
        return what(_client())
    except (Boto3Error, BotoCoreError, ClientError) as exc:
        raise RuntimeError(f"backup store {ENDPOINT}: {exc}".replace(SECRET_KEY, "***")) from exc


def _bucket(client) -> None:
    from botocore.exceptions import ClientError

    try:
        client.head_bucket(Bucket=BUCKET)
    except ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:   # 403: a key that may only write there; the upload will tell
            return
        try:
            client.create_bucket(Bucket=BUCKET)
        except client.exceptions.BucketAlreadyOwnedByYou:   # another node, at the same moment
            pass


def put(source: str | Path, key: str) -> None:
    def upload(client) -> None:
        _bucket(client)
        client.upload_file(str(source), BUCKET, key)
    _ask(upload)


def get(key: str, target: str | Path) -> None:
    _ask(lambda client: client.download_file(BUCKET, key, str(target)))


def delete(key: str) -> None:
    """A store that is away does not keep the record of a backup: what stays in the bucket is logged."""
    try:
        _ask(lambda client: client.delete_object(Bucket=BUCKET, Key=key))
    except RuntimeError as exc:
        log.warning("%s/%s stays in the bucket: %s", BUCKET, key, exc)
