"""Convert a stored image to another disk format (`convert_image`, cast by image-api).

qemu-img writes the new format into a new object of the image (`<image id>-<random>.<format>`), never over the file
image-api serves, so a boot that reads the image meanwhile gets the old bytes whole. qemu-img always writes in WORK_DIR, a
local disk: what it writes has holes (the zeros of a raw file, parts of a vhd), and a CephFS store lost the data next to
holes once the page cache was dropped. The file backend then gets a copy written byte by byte; MinIO gets an upload of it
(a MinIO image is downloaded to WORK_DIR first). image-api
then takes the new object (and removes the old one) or answers 404/409, and the worker removes what it made. A failure is
reported with its reason; the image stays as it was.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import uuid
from pathlib import Path

import requests

from shared import catalog
from shared.internal import internal_headers
from shared.proc import output, run

log = logging.getLogger("image-worker.convert")

IMAGE_STORE_PATH = Path(os.getenv("IMAGE_STORE_PATH", "/var/lib/cloudx/images"))
WORK_DIR = Path(os.getenv("IMAGE_CONVERT_DIR", "/var/lib/cloudx/image-convert"))   # where qemu-img writes
MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "http://127.0.0.1:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin")
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "cloudx-images")
QEMU_FORMAT = {"vhd": "vpc"}   # qemu-img's name of the format
INFO_TIMEOUT = 120


def s3_client():
    import boto3
    from botocore.client import Config

    endpoint = MINIO_ENDPOINT if MINIO_ENDPOINT.startswith(("http://", "https://")) else f"http://{MINIO_ENDPOINT}"
    return boto3.client("s3", endpoint_url=endpoint, aws_access_key_id=MINIO_ACCESS_KEY,
                        aws_secret_access_key=MINIO_SECRET_KEY, config=Config(signature_version="s3v4"))


def _api() -> str:
    return catalog.url("image").rstrip("/")


def _record(image_id: str) -> dict | None:
    response = requests.get(f"{_api()}/images/{image_id}", headers=internal_headers(), timeout=15)
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.json()


def _report(image_id: str, body: dict) -> int | None:
    """image-api's status for the report, None when it was not reached."""
    try:
        response = requests.post(f"{_api()}/internal/images/{image_id}/conversion", json=body, headers=internal_headers(),
                                 timeout=30)
    except requests.RequestException as exc:
        log.warning("conversion of image %s not reported: %s", image_id, exc)
        return None
    return response.status_code


def _info(path: Path) -> dict:
    return json.loads(output(["qemu-img", "info", "--output=json", str(path)], timeout=INFO_TIMEOUT))


def _source_format(path: Path) -> str:
    """The format qemu-img finds in the file (not the one the record names). A file that takes data from another file
    is refused: converting it would copy that file (any file of this node) into the image."""
    info = _info(path)
    if info.get("backing-filename") or (info.get("format-specific", {}).get("data") or {}).get("data-file"):
        raise RuntimeError("the image takes its data from another file; upload it as one file")
    if info.get("format") == "luks":
        raise RuntimeError("the image is a LUKS container: an encrypted image cannot be converted")
    return info["format"]


def _hashes(path: Path) -> tuple[int, str, str]:
    sha256, sha512, size = hashlib.sha256(), hashlib.sha512(), 0
    with path.open("rb") as handle:
        while chunk := handle.read(4 * 1024 * 1024):
            size += len(chunk)
            sha256.update(chunk)
            sha512.update(chunk)
    return size, sha256.hexdigest(), sha512.hexdigest()


def _drop(backend: str, object_name: str | None) -> None:
    if not object_name:
        return
    try:
        if backend == "minio":
            s3_client().delete_object(Bucket=MINIO_BUCKET, Key=object_name)
        else:
            (IMAGE_STORE_PATH / object_name).unlink(missing_ok=True)
    except Exception as exc:   # garbage, not a failure of the image
        log.warning("converted object %s not removed: %s", object_name, exc)


def _copy_into_store(source: Path, dest: Path) -> None:
    """Write `source` to `dest` with plain writes (zeros included, no holes) and flush it to the store."""
    with source.open("rb") as src, dest.open("wb") as out:
        shutil.copyfileobj(src, out, 4 * 1024 * 1024)
        out.flush()
        os.fsync(out.fileno())


def handle_convert_image(args: dict) -> None:
    image_id, disk_format = args["image_id"], args["disk_format"]
    record = _record(image_id)
    if record is None or record.get("status") != "converting":
        log.info("image %s is gone or not converting; nothing to do", image_id)
        return
    backend = record.get("storage_backend") or "file"
    new_name = f"{image_id}-{uuid.uuid4().hex[:8]}.{disk_format}"
    made = None          # the new object, once something may exist under its name
    local: list[Path] = []
    try:
        WORK_DIR.mkdir(parents=True, exist_ok=True)
        target = WORK_DIR / new_name
        local.append(target)
        if backend == "minio":
            source = WORK_DIR / f"{image_id}-{uuid.uuid4().hex[:8]}.download"
            local.append(source)
            s3_client().download_file(MINIO_BUCKET, record["object_name"], str(source))
        else:
            source = IMAGE_STORE_PATH / record["object_name"]
        fmt = _source_format(source)
        log.info("Converting image %s from %s to %s", image_id, fmt, disk_format)
        run(["qemu-img", "convert", "-f", fmt, "-O", QEMU_FORMAT.get(disk_format, disk_format), str(source), str(target)],
            timeout=None)
        size, sha256, sha512 = _hashes(target)
        virtual_size = int(_info(target)["virtual-size"])
        made = new_name
        if backend == "minio":
            s3_client().upload_file(str(target), MINIO_BUCKET, new_name)
        else:
            _copy_into_store(target, IMAGE_STORE_PATH / new_name)
        result = {"object_name": new_name, "disk_format": disk_format, "size": size, "checksum": sha256,
                  "os_hash_value": sha512, "virtual_size": virtual_size}
    except Exception as exc:
        log.warning("conversion of image %s to %s failed: %s", image_id, disk_format, exc)
        _drop(backend, made)
        _report(image_id, {"error": str(exc)[:500]})
        return
    finally:
        for path in local:
            path.unlink(missing_ok=True)
    status = _report(image_id, result)
    if status != 200:   # image-api did not take it (deleted, no longer converting, or not reached)
        log.warning("image-api answered %s for converted image %s; removing %s", status, image_id, new_name)
        _drop(backend, made)
        return
    log.info("Image %s converted to %s (%d bytes)", image_id, disk_format, size)
