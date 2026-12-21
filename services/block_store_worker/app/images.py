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

from shared import image_signature, image_trust
from shared.internal import internal_headers
from shared.proc import output

from . import encrypted_images, luks
from .drivers import ceph, lvm, nfs
from .image_cache import SHA256, ImageCache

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


def inspect(path: str) -> dict:
    """`qemu-img info` of an image file. An image that takes data from another file is refused: converting it would copy
    that file (any file of this node) into the volume."""
    info = json.loads(output(["qemu-img", "info", "--output=json", path], timeout=120))
    if info.get("backing-filename") or (info.get("format-specific", {}).get("data") or {}).get("data-file"):
        raise RuntimeError("the image takes its data from another file; upload it as one file")
    return info


def virtual_size(path: str) -> int:
    """The size of the disk an image file holds, in bytes."""
    return int(inspect(path)["virtual-size"])


def _fits(path: str, size_gb: int, room: int | None = None) -> dict:
    """Check that the image fits; `room` is what the guest will see, when it is less than the volume. Returns its info."""
    info = inspect(path)
    if info.get("format") == "luks":   # copied as plain data, the guest would get a container it cannot open
        raise RuntimeError("the image is encrypted (a LUKS container) but the volume was not made as its copy; "
                           "check that block-store knows the image's key")
    have = int(info["virtual-size"])
    if have > (size_gb * GB if room is None else room):
        raise RuntimeError(f"the volume ({size_gb} GB) is smaller than the image ({have / GB:.1f} GB)")
    return info


def _digest_of(image: dict, url: str):
    """The digest of the bytes this node uses, for the signature check: SHA-256 is the record's checksum, which every
    download into the cache is matched against (and a Ceph base is used only for that checksum); another hash method
    reads the cached file."""
    def compute(method: str) -> bytes:
        checksum = image.get("checksum") or ""
        if method == "SHA-256" and SHA256.match(checksum):
            return bytes.fromhex(checksum)
        h = image_signature.new_hash(method)
        with CACHE.open(image, fetcher(image, url)) as src, open(src, "rb") as fh:
            while chunk := fh.read(4 * 1024 * 1024):
                h.update(chunk)
        return h.digest()
    return compute


def make_volume(lv: str, backend: str, size_gb: int, image: dict, url: str, key_id: str | None = None,
                lvm_type: str = "default", encrypted_image: bool = False, trusted: list[str] | None = None) -> str:
    """Make the volume `lv` from `image`; returns its path. With `key_id` the volume is encrypted: a full copy written
    through the LUKS layer, never a clone (an encrypted volume holds other bytes than the base). An encrypted image
    (`encrypted_image`, `key_id` the volume's copy of its key) is copied as the container it is (encrypted_images).
    Before anything is made the image must pass the signature check (shared.image_trust), with the certificates the
    server trusts (`trusted`)."""
    image_trust.check(image, _digest_of(image, url), trusted)
    if encrypted_image:
        if not key_id:
            raise RuntimeError("the image is encrypted but the volume has no key")
        with CACHE.open(image, fetcher(image, url)) as src:
            inspect(src)   # refuses a file that takes data from another one
            return encrypted_images.make_volume(lv, backend, size_gb, src, key_id, lvm_type=lvm_type)
    if key_id:
        with CACHE.open(image, fetcher(image, url)) as src:
            info = _fits(src, size_gb, luks.guest_bytes(backend, size_gb))
            return luks.create_from_image(backend, lv, size_gb, src, info.get("format") or "raw", key_id, lvm_type=lvm_type)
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
