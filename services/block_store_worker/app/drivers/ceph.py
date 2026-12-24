"""
Ceph RBD volume driver for cloudx block storage.

Requires:
  - STORAGE_CEPH_RBD_DRIVER=true in env
  - Ceph cluster reachable from the host
  - rbd CLI available in container (install ceph-common)
  - CEPH_POOL env var set (e.g. "volumes")
  - CEPH_CONF pointing to ceph.conf (default: /etc/ceph/ceph.conf)
  - CEPH_KEYRING pointing to keyring (optional, uses default if absent)
  - CEPH_USER cephx user, e.g. "cloudx" (optional; rbd and qemu-img both use it)

Volumes are accessed by VMs via libvirt XML network disk:
  <disk type='network' device='disk'>
    <driver name='qemu' type='raw'/>
    <source protocol='rbd' name='{pool}/{image_name}'>
      <host name='{mon_host}' port='6789'/>
    </source>
    <target dev='vdb' bus='virtio'/>
  </disk>
"""

import json
import logging
import os
import secrets
from datetime import datetime

from shared.proc import output, run

log = logging.getLogger(__name__)

CEPH_POOL    = os.getenv("CEPH_POOL", "volumes")
CEPH_CONF    = os.getenv("CEPH_CONF", "/etc/ceph/ceph.conf")
CEPH_KEYRING = os.getenv("CEPH_KEYRING", "")
CEPH_USER    = os.getenv("CEPH_USER", "")  # cephx user without the "client." prefix; empty = the client library default (admin)


def rbd_cmd(*args: str) -> list[str]:
    """The `rbd` command line with the cluster settings, for a caller that streams its input or output."""
    cmd = ["rbd", "--conf", CEPH_CONF]
    if CEPH_USER:
        cmd += ["--id", CEPH_USER]
    if CEPH_KEYRING:
        cmd += ["--keyring", CEPH_KEYRING]
    return cmd + list(args)


def _rbd(*args: str, timeout: float | None = 300) -> str:
    return output(rbd_cmd(*args), timeout=timeout)  # CommandError (a RuntimeError) on failure


def _ceph(*args: str, timeout: float | None = 60) -> str:
    """The `ceph` CLI with the cluster settings `_rbd` uses."""
    cmd = ["ceph", "--conf", CEPH_CONF]
    if CEPH_USER:
        cmd += ["--id", CEPH_USER]
    if CEPH_KEYRING:
        cmd += ["--keyring", CEPH_KEYRING]
    cmd += list(args)
    return output(cmd, timeout=timeout)


def pool() -> str:
    if not CEPH_POOL:
        raise RuntimeError("CEPH_POOL is not configured. Set it in .env")
    return CEPH_POOL


def create(image_name: str, size_gb: int) -> str:
    """Create an RBD image. Returns rbd://pool/image_name path identifier."""
    p = pool()
    _rbd("create", f"{p}/{image_name}", "--size", f"{size_gb * 1024}M",
         "--image-feature", "layering,exclusive-lock")  # the lock lets a new guest break a dead one's hold
    return f"rbd:{p}/{image_name}"


def qemu_target(image_name: str) -> str:
    """The rbd: URL qemu-img takes for an image, with the cephx user, config and keyring (CEPH_ARGS is not read by qemu-img)."""
    target = f"rbd:{pool()}/{image_name}"
    if CEPH_USER:
        target += f":id={CEPH_USER}"
    target += f":conf={CEPH_CONF}"
    if CEPH_KEYRING:
        target += f":keyring={CEPH_KEYRING}"
    return target


def create_from_source(image_name: str, source_path: str, size_gb: int, keep_size: bool = False, source_raw: bool = False) -> str:
    """Convert an image file (qcow2, raw, ...) into a new raw RBD image of size_gb. `keep_size` leaves the image as big as the
    file (a restored LUKS container is bigger than size_gb by its header, and a shrink would cut its end). `source_raw` reads the
    file as raw instead of probing its format: a backup is a raw export, and a probe would open the LUKS container of an encrypted
    volume's backup and ask for a key.

    Used when creating a boot volume from an image. Returns the rbd path identifier. A failed conversion is an
    error: importing the file as-is would put qcow2 bytes in an image the VM reads as raw.
    """
    p = pool()
    target = qemu_target(image_name)
    source_format = ["-f", "raw"] if source_raw else []
    run(["qemu-img", "convert", *source_format, "-O", "raw", source_path, target], timeout=None)  # needs qemu-utils on this node
    if keep_size:
        return f"rbd:{p}/{image_name}"

    # Resize if needed (source might be smaller than requested size)
    try:
        _rbd("resize", f"{p}/{image_name}", "--size", f"{size_gb * 1024}M", "--allow-shrink")
    except RuntimeError as exc:
        if "new size is equal to original size" not in str(exc):  # the image already has the size asked for: nothing to do
            raise
    return f"rbd:{p}/{image_name}"


def delete(image_name: str) -> None:
    """Remove an RBD image."""
    _rbd("rm", f"{pool()}/{image_name}")


def has_snapshots(image_name: str) -> bool:
    """Whether the image has snapshots. Raises when Ceph cannot say."""
    return bool(_rbd_json("snap", "ls", f"{pool()}/{image_name}"))


def rename(image_name: str, new_name: str) -> None:
    _rbd("rename", f"{pool()}/{image_name}", f"{pool()}/{new_name}")


def extend(image_name: str, new_size_gb: int) -> None:
    """Resize an RBD image to new_size_gb."""
    _rbd("resize", f"{pool()}/{image_name}", "--size", f"{new_size_gb * 1024}M", "--allow-shrink")


def snapshot(image_name: str, snapshot_name: str, _size_gb: int = 0) -> str:
    """Create an RBD snapshot. Returns rbd:pool/image@snap path.

    _size_gb is ignored for Ceph (snapshots are free in Ceph).
    """
    p = pool()
    _rbd("snap", "create", f"{p}/{image_name}@{snapshot_name}")
    return f"rbd:{p}/{image_name}@{snapshot_name}"


def _rbd_json(*args: str):
    out = _rbd(*args, "--format", "json")
    return json.loads(out) if out.strip() else None


def _children(spec: str) -> list[str]:
    """`pool/image` of every image cloned from the snapshot `spec` (newer rbd prints objects, older ones strings)."""
    found = []
    for child in _rbd_json("children", spec) or []:
        found.append(f"{child['pool']}/{child['image']}" if isinstance(child, dict) else child)
    return found


def delete_snapshot(path: str) -> None:
    """Remove the RBD snapshot a snapshot() call created; path is the rbd:pool/image@snap it returned.

    Restoring a volume from the snapshot clones it, which protects it, and rbd will not remove a protected snapshot or one
    that still has clones. The volumes restored from it are flattened first (they become independent copies and keep their
    data), then the snapshot is unprotected and removed.
    """
    spec = path.removeprefix("rbd:")
    for child in _children(spec):
        _rbd("flatten", child, timeout=None)
    if (_rbd_json("info", spec) or {}).get("protected") == "true":
        _rbd("snap", "unprotect", spec)
    _rbd("snap", "rm", spec)


def clone(source_image: str, source_snap: str, dest_image: str) -> str:
    """Clone an RBD image from a protected snapshot."""
    p = pool()
    try:
        _rbd("snap", "protect", f"{p}/{source_image}@{source_snap}")
    except RuntimeError as exc:
        if "already protected" not in str(exc):  # by an earlier clone
            raise
    _rbd("clone", f"{p}/{source_image}@{source_snap}", f"{p}/{dest_image}")
    return f"rbd:{p}/{dest_image}"


def copy(source_image: str, dest_image: str) -> str:
    """A full, independent copy of an RBD image (`rbd cp`). The copy keeps the source's size and, for an encrypted volume,
    its LUKS header, so the key that opens the source opens the copy. No snapshot is left on the source."""
    p = pool()
    _rbd("cp", f"{p}/{source_image}", f"{p}/{dest_image}")
    return f"rbd:{p}/{dest_image}"


# ── Base images: one RBD per image, cloned for every volume made from it ──────────────────────────────────────────

BASE_PREFIX = "img-"
BASE_SNAP = "base"
VOLUME_FEATURES = "layering,exclusive-lock"   # what create() gives a volume
GB = 1024 ** 3


def base_name(image_id: str) -> str:
    """The RBD that holds the image `image_id` converted to raw, the parent of every volume made from it."""
    return BASE_PREFIX + image_id.replace("-", "")


def _missing(exc: Exception) -> bool:
    return "No such file or directory" in str(exc)


def _meta(name: str, key: str) -> str | None:
    """A metadata value of the image `name`; None when the image or the key is not there."""
    try:
        return _rbd("image-meta", "get", f"{pool()}/{name}", key)
    except RuntimeError as exc:
        if _missing(exc):
            return None
        raise


def base_checksum(name: str) -> str | None:
    """The checksum of the image the base `name` was made from; None when there is no base."""
    return _meta(name, "cloudx.checksum")


def base_image_id(name: str) -> str | None:
    return _meta(name, "cloudx.image_id")


def drop_temp_base(name: str) -> None:
    """Remove an image with its snapshot `base` (a half-made base), whatever state it is in."""
    spec = f"{pool()}/{name}"
    for args in (("snap", "unprotect", f"{spec}@{BASE_SNAP}"), ("snap", "rm", f"{spec}@{BASE_SNAP}"), ("rm", spec)):
        try:
            _rbd(*args)
        except RuntimeError as exc:   # best-effort: a step that has nothing left to undo fails
            log.debug("cleanup of %s: %s", name, exc)


def create_base(name: str, image_id: str, checksum: str, source_path: str) -> None:
    """Make the base `name` from an image file: convert it to raw under a temporary name, record the image, snapshot
    and protect it, then rename it into place. Another worker that made the same base first wins: the copy made here is
    removed. Any other failure removes the copy and raises."""
    p = pool()
    tmp = f"{name}-tmp-{secrets.token_hex(4)}"
    try:
        run(["qemu-img", "convert", "-O", "raw", source_path, qemu_target(tmp)], timeout=None)
        _rbd("image-meta", "set", f"{p}/{tmp}", "cloudx.image_id", image_id)
        _rbd("image-meta", "set", f"{p}/{tmp}", "cloudx.checksum", checksum)
        _rbd("snap", "create", f"{p}/{tmp}@{BASE_SNAP}")
        _rbd("snap", "protect", f"{p}/{tmp}@{BASE_SNAP}")
        try:
            _rbd("rename", f"{p}/{tmp}", f"{p}/{name}")
        except RuntimeError as exc:
            if "File exists" not in str(exc):
                raise
            log.info("Base %s was made by another worker first; dropping %s", name, tmp)
            drop_temp_base(tmp)
            return
    except Exception:
        drop_temp_base(tmp)
        raise
    log.info("Made base %s for image %s", name, image_id)


def size_bytes(name: str) -> int:
    return int((_rbd_json("info", f"{pool()}/{name}") or {})["size"])


def clone_base(name: str, dest_image: str, size_gb: int) -> str:
    """A volume of `size_gb` that is a copy-on-write clone of the base `name`. A volume smaller than the image is
    refused: it would cut the image's end."""
    p = pool()
    have, want = size_bytes(name), size_gb * GB
    if have > want:
        raise RuntimeError(f"the volume ({size_gb} GB) is smaller than the image ({have / GB:.1f} GB)")
    _rbd("clone", f"{p}/{name}@{BASE_SNAP}", f"{p}/{dest_image}", "--image-feature", VOLUME_FEATURES)
    if want > have:
        _rbd("resize", f"{p}/{dest_image}", "--size", f"{size_gb * 1024}M")
    return f"rbd:{p}/{dest_image}"


def parent_of(image_name: str) -> str | None:
    """The base the volume `image_name` was cloned from, or None (not a clone, or a clone of a snapshot)."""
    parent = (_rbd_json("info", f"{pool()}/{image_name}") or {}).get("parent") or {}
    image = parent.get("image") or ""
    if parent.get("pool") == pool() and parent.get("snapshot") == BASE_SNAP and image.startswith(BASE_PREFIX):
        return image
    return None


def remove_base(name: str) -> bool:
    """Remove the base `name` if no volume depends on it any more; False (and nothing changed) while one does."""
    spec = f"{pool()}/{name}@{BASE_SNAP}"
    if _children(spec):
        return False
    try:
        _rbd("snap", "unprotect", spec)
    except RuntimeError as exc:
        if "not protected" not in str(exc):   # busy: a clone in the trash, or one made just now
            log.info("Base %s kept: %s", name, exc)
            return False
    _rbd("snap", "rm", spec)
    _rbd("rm", f"{pool()}/{name}")
    log.info("Removed base %s", name)
    return True


def created_at(name: str) -> datetime | None:
    """When the image `name` was made (rbd's create_timestamp, local time), or None when rbd does not say."""
    stamp = (_rbd_json("info", f"{pool()}/{name}") or {}).get("create_timestamp")
    try:
        return datetime.strptime(stamp, "%a %b %d %H:%M:%S %Y") if stamp else None
    except ValueError:
        return None


def list_bases() -> list[str]:
    """The bases in the pool (half-made ones, with -tmp- in the name, included)."""
    return [n for n in list_images() if n.startswith(BASE_PREFIX)]


def _info_exists(spec: str) -> bool:
    try:
        _rbd("info", spec)
        return True
    except RuntimeError as exc:
        if "No such file or directory" in str(exc):   # rbd: error opening image ...: (2) No such file or directory
            return False
        raise


FENCED = "31536000"  # seconds, a year: a client that never heard that it was cut off writes again once its entry has ended


def fence(image_name: str) -> str:
    """Blocklist every client that has the image open, so a guest on a dead node cannot write to it any more: the
    watchers (`rbd status`; an image made before the exclusive-lock feature was added to `create` may have no lock) and
    the owner of the lock, which has no watch any more when its node is cut off from Ceph as well.
    The lock goes too. The next client would break it otherwise, and that blocks the old owner for an hour in place of
    the entry made here. "ok", or "no-watcher" when nobody has the image open (a powered-off node with an image that has
    no lock). A refused blocklist (the cephx key needs `osd blocklist`) raises."""
    spec = f"{pool()}/{image_name}"
    status = json.loads(_rbd("status", spec, "--format", "json") or "{}")
    locks = _rbd_json("lock", "ls", spec) or []
    addresses = list(dict.fromkeys(x["address"] for x in [*status.get("watchers", []), *locks] if x.get("address")))
    for address in addresses:
        _ceph("osd", "blocklist", "add", address, FENCED)
        log.info("Blocklisted %s of image %s", address, image_name)
    for lock in locks:
        _rbd("--rbd-blocklist-on-break-lock=false", "lock", "rm", spec, lock["id"], lock["locker"])
    return "ok" if addresses else "no-watcher"


def exists(image_name: str) -> bool:
    return _info_exists(f"{pool()}/{image_name}")


def snapshot_exists(path: str) -> bool:
    """Whether the RBD snapshot a snapshot() call created is still there; path is the rbd:pool/image@snap it returned."""
    return _info_exists(path.removeprefix("rbd:"))


def list_images() -> list[str]:
    try:
        out = _rbd("ls", pool(), "--format", "json")
        return json.loads(out)
    except Exception as exc:
        log.warning("rbd ls failed: %s", exc)
        return []


def get_mon_host() -> str:
    """Extract monitor host from ceph.conf for libvirt XML generation."""
    import configparser
    cfg = configparser.ConfigParser()
    cfg.read(CEPH_CONF)
    return cfg.get("global", "mon_host", fallback="127.0.0.1")


def libvirt_disk_xml(image_name: str, dev: str = "sda", bus: str = "scsi") -> str:
    """
    Generate libvirt XML for attaching a Ceph RBD volume to a VM.
    Used by compute_worker when creating/attaching volumes with backend=ceph.
    """
    p    = pool()
    host = get_mon_host()
    disk = f"""<disk type='network' device='disk'>
  <driver name='qemu' type='raw' cache='none'/>
  <source protocol='rbd' name='{p}/{image_name}'>
    <host name='{host}' port='6789'/>
  </source>
  <target dev='{dev}' bus='{bus}'/>
</disk>"""
    return disk


# ── QoS Enforcement ───────────────────────────────────────────────────────────

def set_qos(image_name: str, max_iops: int | None = None, max_throughput_mbps: int | None = None) -> None:
    """
    Apply QoS limits to a Ceph RBD image using rbd config image set.

    Args:
        image_name: the RBD image name (without pool prefix).
        max_iops: maximum IOPS limit (both read + write combined).
        max_throughput_mbps: maximum throughput in MB/s (converted to BPS for Ceph).

    These map to Ceph's per-image config keys:
        rbd_qos_iops_limit   — combined read+write IOPS ceiling
        rbd_qos_bps_limit    — combined read+write bytes-per-second ceiling
    """
    image_ref = f"{pool()}/{image_name}"
    if max_iops is not None and max_iops > 0:
        _rbd("config", "image", "set", image_ref, "rbd_qos_iops_limit", str(max_iops))
        log.info("Ceph QoS: set rbd_qos_iops_limit=%d on %s", max_iops, image_ref)
    if max_throughput_mbps is not None and max_throughput_mbps > 0:
        # Ceph uses bytes-per-second
        bps = max_throughput_mbps * 1024 * 1024
        _rbd("config", "image", "set", image_ref, "rbd_qos_bps_limit", str(bps))
        log.info("Ceph QoS: set rbd_qos_bps_limit=%d on %s", bps, image_ref)


def clear_qos(image_name: str) -> None:
    """Remove any QoS limits from a Ceph RBD image."""
    image_ref = f"{pool()}/{image_name}"
    for key in ("rbd_qos_iops_limit", "rbd_qos_bps_limit"):
        try:
            _rbd("config", "image", "remove", image_ref, key)
        except RuntimeError:
            pass  # key may not exist; ignore
    log.info("Ceph QoS: cleared QoS config on %s", image_ref)
