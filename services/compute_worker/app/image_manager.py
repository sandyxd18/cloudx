import hashlib
import re
from pathlib import Path

import requests
from shared import catalog, disk_image, image_signature, image_trust
from shared.internal import internal_headers

from .config import IMAGE_CACHE_DIR
from .utils import ensure_dir, run


def cached_image_path(image: dict) -> Path:
    suffix = Path(image.get("filename") or image.get("object_name") or "image.qcow2").suffix or ".qcow2"
    return IMAGE_CACHE_DIR / f"{image['id']}{suffix}"


def fetch_image_meta(image_ref: str) -> dict:
    """Fetch image metadata from image-api by id or name."""
    response = requests.get(f"{catalog.url('image').rstrip('/')}/images/{image_ref}", headers=internal_headers(), timeout=15)
    response.raise_for_status()
    return response.json()


SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _checksum_file(target: Path) -> Path:
    return target.with_suffix(target.suffix + ".sha256")


def download_image(image: dict) -> Path:
    """The image in the node's cache. A download is matched against the record's SHA-256 checksum (image-api records one
    for every image), and a cached file is used only for the checksum it was downloaded for."""
    ensure_dir(IMAGE_CACHE_DIR)
    target = cached_image_path(image)
    expected_size = image.get("size")
    checksum = image.get("checksum") or ""
    known = _checksum_file(target).read_text().strip() if _checksum_file(target).exists() else None
    if target.exists() and (not expected_size or target.stat().st_size == expected_size) and (
            known == checksum if SHA256.match(checksum) else True):
        return target
    url = f"{catalog.url('image').rstrip('/')}/images/{image['id']}/download"
    tmp = target.with_suffix(target.suffix + ".part")
    digest = hashlib.sha256()
    with requests.get(url, headers=internal_headers(), stream=True, timeout=60) as response:
        response.raise_for_status()
        with tmp.open("wb") as handle:
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    digest.update(chunk)
                    handle.write(chunk)
    if SHA256.match(checksum) and digest.hexdigest() != checksum:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"the downloaded image {image['id']} does not match its checksum ({digest.hexdigest()} != {checksum})")
    tmp.replace(target)
    _checksum_file(target).write_text(digest.hexdigest())
    return target


def _digest_of(image: dict, path: Path):
    """For the signature check: SHA-256 is the checksum the file was matched against, another method reads the file."""
    def compute(method: str) -> bytes:
        checksum = image.get("checksum") or ""
        if method == "SHA-256" and SHA256.match(checksum):
            return bytes.fromhex(checksum)
        h = image_signature.new_hash(method)
        with path.open("rb") as fh:
            while chunk := fh.read(4 * 1024 * 1024):
                h.update(chunk)
        return h.digest()
    return compute


def create_overlay(base_image: Path, overlay: Path, disk_gb: int) -> Path:
    overlay.parent.mkdir(parents=True, exist_ok=True)
    if not overlay.exists():
        run(["qemu-img", "create", "-f", "qcow2", "-F", "qcow2", "-b", str(base_image), str(overlay)])
    run(["qemu-img", "resize", str(overlay), f"{disk_gb}G"])
    return overlay


def download_and_prepare_disk(image_ref: str, target: Path, trusted: list[str] | None = None) -> Path:
    """Download image by ref (id or name), convert to standalone qcow2 at target path.

    Used by rebuild and rescue operations.  If target already exists it is overwritten. The image must pass the signature
    check (shared.image_trust) with the server's trusted certificates first.
    """
    image = fetch_image_meta(image_ref)
    cached = download_image(image)
    image_trust.check(image, _digest_of(image, cached), trusted)
    info = disk_image.check(cached)   # this worker is root: an image must not bring a file of the node into the disk
    target.parent.mkdir(parents=True, exist_ok=True)
    # Convert to standalone qcow2 (breaks backing-file chain if image is an overlay)
    run(["qemu-img", "convert", "-f", info["format"], "-O", "qcow2", str(cached), str(target)], timeout=3600)
    return target
