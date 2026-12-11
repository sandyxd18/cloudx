"""Volumes made from images.

On Ceph a volume from an image is a copy-on-write clone of the image's base (one RBD per image, see the RBD driver),
made the first time a volume of that image is asked for; a base made from another checksum of the image is not used,
and the volume is then a full copy. `ceph_image_clone = false` makes every volume a full copy. LVM and NFS convert the
image file. Every backend reads the file from the node's image cache (`image_cache_dir`, `image_cache_max_gb`; 0
turns the cache off). A volume smaller than the image is refused.

A base is removed once its image is gone from image-api and no volume depends on it: when a volume cloned from it is
deleted, and by the reconciler's sweep, which also drops half-made bases older than TEMP_BASE_MAX_AGE and the cached
files of deleted images.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta

import requests

from shared.internal import internal_headers
from shared.proc import output

from .drivers import ceph, lvm, nfs
from .image_cache import ImageCache

log = logging.getLogger(__name__)

CEPH_IMAGE_CLONE = os.getenv("CEPH_IMAGE_CLONE", "true").lower() == "true"
IMAGE_CACHE_DIR = os.getenv("IMAGE_CACHE_DIR", "/var/lib/cloudx/image-cache")
IMAGE_CACHE_MAX_GB = float(os.getenv("IMAGE_CACHE_MAX_GB", "20") or 0)
CACHE = ImageCache(IMAGE_CACHE_DIR, int(IMAGE_CACHE_MAX_GB * 1024 ** 3))
TEMP_BASE_MAX_AGE = timedelta(hours=6)   # a conversion that has run this long has died with its worker
GB = 1024 ** 3


def ceph_enabled() -> bool:
    return os.getenv("STORAGE_CEPH_RBD_DRIVER", "false").lower() == "true"


def record(ref: str, url: str) -> dict:
    """The image-api record of the image `ref` (id or name)."""
    resp = requests.get(f"{url}/images/{ref}", headers=internal_headers(), timeout=15)
    resp.raise_for_status()
    return resp.json()


def fetcher(image: dict, url: str):
    """A function that writes the image's bytes, streamed from image-api, to the file it is given."""
    def write(fh) -> None:
        with requests.get(f"{url}/images/{image['id']}/download", headers=internal_headers(), timeout=300,
                          stream=True) as dl:
            dl.raise_for_status()
            for chunk in dl.iter_content(chunk_size=4 * 1024 * 1024):
                if chunk:
                    fh.write(chunk)
    return write


def gone(image_id: str, url: str) -> bool:
    """Whether image-api says the image no longer exists (404). Any other answer, or none, keeps what depends on it."""
    try:
        resp = requests.get(f"{url}/images/{image_id}", headers=internal_headers(), timeout=10)
    except requests.RequestException as exc:
        log.info("image-api not reached for image %s: %s", image_id, exc)
        return False
    return resp.status_code == 404


def virtual_size(path: str) -> int:
    """The size of the disk an image file holds, in bytes (`qemu-img info`)."""
    return int(json.loads(output(["qemu-img", "info", "--output=json", path], timeout=120))["virtual-size"])


def _fits(path: str, size_gb: int) -> None:
    have = virtual_size(path)
    if have > size_gb * GB:
        raise RuntimeError(f"the volume ({size_gb} GB) is smaller than the image ({have / GB:.1f} GB)")


def make_volume(lv: str, backend: str, size_gb: int, image: dict, url: str) -> str:
    """Make the volume `lv` from `image`; returns its path."""
    checksum = image.get("checksum") or ""
    if backend == "ceph" and CEPH_IMAGE_CLONE:
        base = ceph.base_name(image["id"])
        have = ceph.base_checksum(base)
        if have is None:
            with CACHE.open(image, fetcher(image, url)) as src:
                _fits(src, size_gb)   # before a base is made for a volume that cannot use it
                ceph.create_base(base, image["id"], checksum, src)
            have = ceph.base_checksum(base)   # the one another worker made first, if so
        if have == checksum:
            return ceph.clone_base(base, lv, size_gb)
        log.warning("Base %s was made from another version of image %s; copying the image in full", base, image["id"])
    with CACHE.open(image, fetcher(image, url)) as src:
        _fits(src, size_gb)
        if backend == "lvm":
            return lvm.create_from_source(lv, src, size_gb)
        if backend == "ceph":
            return ceph.create_from_source(lv, src, size_gb)
        return nfs.create_from_source(lv, src, size_gb)


def base_parent(lv: str) -> str | None:
    """The base the Ceph volume `lv` was cloned from, if any (None also when Ceph cannot say)."""
    try:
        return ceph.parent_of(lv)
    except Exception as exc:   # best-effort: the volume is deleted anyway; the sweep finds the base later
        log.info("parent of %s unknown: %s", lv, exc)
        return None


def release_base(name: str, url: str) -> bool:
    """Remove the base `name` if its image is gone and no volume depends on it."""
    image_id = ceph.base_image_id(name)
    if image_id and gone(image_id, url):
        return ceph.remove_base(name)
    return False


def sweep(url: str) -> None:
    """Remove the unused bases of deleted images, half-made bases left by a dead worker, and the cached files of
    deleted images. Errors are logged; the next sweep tries again."""
    if ceph_enabled():
        for name in ceph.list_bases():
            try:
                if "-tmp-" in name:
                    made = ceph.created_at(name)
                    if made and datetime.now() - made > TEMP_BASE_MAX_AGE:
                        log.info("Dropping half-made base %s (made %s)", name, made)
                        ceph.drop_temp_base(name)
                else:
                    release_base(name, url)
            except Exception as exc:   # best-effort: one base must not stop the others
                log.warning("Base %s: %s", name, exc)
    for image_id in CACHE.forget(lambda image_id: gone(image_id, url)):
        log.info("Cached file of deleted image %s dropped", image_id)
