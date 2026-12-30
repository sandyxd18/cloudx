import ipaddress
import logging
import grp
import os
import pwd
import re
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

from . import network_manager
from .config import LIBVIRT_URI, VM_NAME_PREFIX
from .utils import short_id

log = logging.getLogger("compute-worker")

try:
    import libvirt
except ImportError:  # pragma: no cover - allows XML tests without host libvirt bindings
    libvirt = None


def domain_name(server_name: str, server_id: str) -> str:
    safe_name = "".join(ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in server_name.lower())
    return f"{VM_NAME_PREFIX}-{safe_name}-{short_id(server_id, 8)}"


def _disk_path_type(path: str | Path) -> str:
    """Detect the storage type from a volume path.

    Returns:
      'block' — LVM block device  (/dev/...)
      'rbd'   — Ceph RBD network  (rbd:...)
      'file'  — legacy file disk  (anything else, e.g. *.qcow2)
    """
    s = str(path)
    if s.startswith("/dev/"):
        return "block"
    if s.startswith("rbd:"):
        return "rbd"
    return "file"


MON_V1_PORT = "6789"


def _parse_mon_hosts(raw: str) -> list[tuple[str, str]]:
    """Monitor endpoints from a ceph.conf mon_host value, one (host, port) per monitor.

    Handles the cephadm form '[v2:ip:3300/0,v1:ip:6789/0] [v2:...]', plain 'ip,ip' and 'host:port'. A monitor listed
    with both protocols is given by its v1 address, the port libvirt's <host> has always meant; a v2-only one by its v2 port.
    """
    endpoints = []
    for entry in re.findall(r"\[[^\]]*\]|[^\s,\[\]]+", raw):
        addrs = []
        for part in entry.strip("[]").split(","):
            part = part.strip().split("/")[0]
            version = None
            if part[:3] in ("v1:", "v2:"):
                version, part = part[:2], part[3:]
            host, sep, port = part.rpartition(":")
            if not sep:
                host, port = part, MON_V1_PORT
            addrs.append((version, host, port))
        if not addrs:
            continue
        v1 = [a for a in addrs if a[0] in (None, "v1")]
        _, host, port = (v1 or addrs)[0]
        endpoints.append((host, port))
    return endpoints


def _rbd_parts(rbd_path: str) -> tuple[str, str, list[tuple[str, str]]]:
    """Parse 'rbd:pool/image' → (pool, image, [(mon_host, port), ...])."""
    import configparser, os as _os
    without_prefix = rbd_path[len("rbd:"):]
    pool, _, image = without_prefix.partition("/")
    image = image.split("@")[0]   # strip snapshot suffix if present
    # Read mon_host from ceph.conf
    ceph_conf = _os.getenv("CEPH_CONF", "/etc/ceph/ceph.conf")
    cfg = configparser.ConfigParser()
    cfg.read(ceph_conf)
    mon_host = cfg.get("global", "mon_host", fallback="127.0.0.1")
    return pool, image, _parse_mon_hosts(mon_host)


LUKS_NAMESPACE = uuid.UUID("5d7f0c1e-3b8a-4c52-9e0d-6c1f2a9b7e41")  # fixed: one key id always gives the same secret UUID


def luks_secret_uuid(key_id: str) -> str:
    """UUID of the libvirt secret that holds the passphrase of key `key_id`. Derived from the id, so the domain XML of a guest
    names the same secret on every node and after a restart of libvirt."""
    return str(uuid.uuid5(LUKS_NAMESPACE, key_id))


def ensure_luks_secret(key_id: str, passphrase: str) -> str:
    """Define (or redefine) the libvirt secret of `key_id` with its passphrase and return its UUID. The secret is persistent, so a
    guest that is stopped and started again does not need block-store; libvirt keeps it root-only on this node."""
    secret_uuid = luks_secret_uuid(key_id)
    xml = (f"<secret ephemeral='no' private='yes'><uuid>{secret_uuid}</uuid>"
           f"<usage type='volume'><volume>cloudx-luks-{key_id}</volume></usage></secret>")
    conn = connect()
    try:
        conn.secretDefineXML(xml, 0).setValue(passphrase.encode("utf-8"), 0)
    finally:
        conn.close()
    return secret_uuid


def drop_luks_secret(key_id: str) -> None:
    """Remove the libvirt secret of `key_id`; a secret that is not there is fine."""
    conn = connect()
    try:
        try:
            secret = conn.secretLookupByUUIDString(luks_secret_uuid(key_id))
        except Exception:  # best-effort: libvirt says "no such secret" with a generic libvirtError; nothing to undefine then
            return
        secret.undefine()
    finally:
        conn.close()


def luks_secret_in_use(key_id: str) -> bool:
    """True when a domain of this node (running or defined) has a disk that names the secret of `key_id`."""
    return _secret_uuid_in_use(luks_secret_uuid(key_id))


def _secret_uuid_in_use(wanted: str) -> bool:
    conn = connect()
    try:
        for domain in conn.listAllDomains(0):
            root = ET.fromstring(domain.XMLDesc(0))
            if any(s.get("uuid") == wanted for s in root.iterfind(".//disk//encryption/secret")):
                return True
        return False
    finally:
        conn.close()


def disk_luks_secrets(name: str) -> list[str]:
    """UUIDs of the LUKS passphrase secrets the disks of domain `name` name (not the cephx one); [] without such a domain."""
    conn = connect()
    try:
        try:
            root = ET.fromstring(conn.lookupByName(name).XMLDesc(0))
        except Exception:  # best-effort: no such domain (already gone), so nothing to clean up after it
            return []
        return [s.get("uuid") for s in root.iterfind(".//disk//encryption/secret") if s.get("uuid")]
    finally:
        conn.close()


def drop_unused_luks_secrets(uuids) -> None:
    """Undefine each of these secrets that no domain of this node names any more (a missing one is fine)."""
    for uuid in dict.fromkeys(uuids):
        if _secret_uuid_in_use(uuid):
            continue
        conn = connect()
        try:
            try:
                secret = conn.secretLookupByUUIDString(uuid)
            except Exception:  # best-effort: the secret is already gone
                continue
            secret.undefine()
            log.info("dropped the libvirt secret %s: no guest here uses it any more", uuid)
        finally:
            conn.close()


def _add_encryption(source: ET.Element, secret_uuid: str | None) -> None:
    """<encryption format='luks'> inside a disk's <source>: libvirt/QEMU unlock the LUKS container with the passphrase secret."""
    if not secret_uuid:
        return
    encryption = ET.SubElement(source, "encryption", format="luks")
    ET.SubElement(encryption, "secret", type="passphrase", uuid=secret_uuid)


def _rbd_disk_element(parent: ET.Element | None, disk_path: str | Path, target_dev: str, bus: str,
                      encryption_secret: str | None = None) -> ET.Element:
    """<disk type='network'> for an RBD image: every monitor as a <host>, and the cephx <auth> when CEPH_SECRET_UUID names the
    libvirt secret holding the key of CEPH_USER (default cloudx), see scripts/setup-ceph-libvirt-secret.sh."""
    import os as _os
    pool, image, hosts = _rbd_parts(str(disk_path))
    disk = ET.Element("disk", type="network", device="disk") if parent is None else ET.SubElement(parent, "disk", type="network", device="disk")
    ET.SubElement(disk, "driver", name="qemu", type="raw", cache="none")
    source = ET.SubElement(disk, "source", protocol="rbd", name=f"{pool}/{image}")
    for host, port in hosts:
        ET.SubElement(source, "host", name=host, port=port)
    _add_encryption(source, encryption_secret)
    secret_uuid = ceph_secret_uuid()
    if secret_uuid:
        auth = ET.SubElement(disk, "auth", username=_os.getenv("CEPH_USER", "cloudx"))
        ET.SubElement(auth, "secret", type="ceph", uuid=secret_uuid)
    ET.SubElement(disk, "target", dev=target_dev, bus=bus)
    return disk


def _add_iotune(disk: ET.Element, max_iops: int | None, max_throughput: int | None) -> None:
    """Throttle a disk in QEMU with <iotune> (a volume type's `max_iops` and `max_throughput` in MB/s, read and write
    together). A limit that is missing or 0 sets nothing. An RBD disk is not passed here: Ceph keeps the limit on the image."""
    limits = []
    if max_throughput and max_throughput > 0:
        limits.append(("total_bytes_sec", max_throughput * 1024 * 1024))
    if max_iops and max_iops > 0:
        limits.append(("total_iops_sec", max_iops))
    if not limits:
        return
    iotune = ET.SubElement(disk, "iotune")
    for tag, value in limits:
        ET.SubElement(iotune, tag).text = str(value)


def _build_boot_disk_element(devices: ET.Element, disk_path: str | Path,
                             max_iops: int | None = None, max_throughput: int | None = None,
                             encryption_secret: str | None = None) -> None:
    """Append the correct root-disk XML element to <devices> based on path type. `encryption_secret`: the libvirt secret
    that unlocks an encrypted root volume (LUKS on LVM and Ceph, LUKS inside the qcow2 on NFS)."""
    path_type = _disk_path_type(disk_path)

    if path_type == "block":
        # LVM block device
        disk = ET.SubElement(devices, "disk", type="block", device="disk")
        ET.SubElement(disk, "driver", name="qemu", type="raw", cache="none", io="native")
        _add_encryption(ET.SubElement(disk, "source", dev=str(disk_path)), encryption_secret)
        ET.SubElement(disk, "target", dev="sda", bus="scsi")
        ET.SubElement(disk, "address", type="drive", controller="0", bus="0", target="0", unit="0")
        _add_iotune(disk, max_iops, max_throughput)

    elif path_type == "rbd":
        # Ceph RBD network disk
        disk = _rbd_disk_element(devices, disk_path, "sda", "scsi", encryption_secret=encryption_secret)
        ET.SubElement(disk, "address", type="drive", controller="0", bus="0", target="0", unit="0")

    else:
        # Legacy file disk (qcow2)
        disk = ET.SubElement(devices, "disk", type="file", device="disk")
        ET.SubElement(disk, "driver", name="qemu", type="qcow2", cache="none")
        _add_encryption(ET.SubElement(disk, "source", file=str(disk_path)), encryption_secret)
        ET.SubElement(disk, "target", dev="sda", bus="scsi")
        ET.SubElement(disk, "address", type="drive", controller="0", bus="0", target="0", unit="0")
        _add_iotune(disk, max_iops, max_throughput)


def domain_xml(
    name: str,
    memory_mb: int,
    vcpus: int,
    disk_path: str | Path,
    seed_iso: str | Path,
    tap_name: str,
    mac_address: str,
    extra_interfaces: list[tuple[str, str]] | None = None,
    root_max_iops: int | None = None,
    root_max_throughput: int | None = None,
    root_encryption_secret: str | None = None,
) -> str:
    domain = ET.Element("domain", type="kvm")
    ET.SubElement(domain, "name").text = name
    ET.SubElement(domain, "memory", unit="MiB").text = str(memory_mb)
    ET.SubElement(domain, "currentMemory", unit="MiB").text = str(memory_mb)
    ET.SubElement(domain, "vcpu", placement="static").text = str(vcpus)
    os_el = ET.SubElement(domain, "os")
    ET.SubElement(os_el, "type", arch="x86_64", machine="pc").text = "hvm"
    ET.SubElement(os_el, "boot", dev="hd")

    # ACPI and APIC are needed so the VM can shut down/reboot properly
    # and so the serial console works well
    features = ET.SubElement(domain, "features")
    ET.SubElement(features, "acpi")
    ET.SubElement(features, "apic")

    clock = ET.SubElement(domain, "clock", offset="utc")
    ET.SubElement(clock, "timer", name="rtc", tickpolicy="catchup")
    ET.SubElement(clock, "timer", name="pit", tickpolicy="delay")
    ET.SubElement(clock, "timer", name="hpet", present="no")
    ET.SubElement(clock, "timer", name="kvmclock", present="yes")

    ET.SubElement(domain, "on_poweroff").text = "destroy"
    ET.SubElement(domain, "on_reboot").text = "restart"
    ET.SubElement(domain, "on_crash").text = "restart"
    devices = ET.SubElement(domain, "devices")
    ET.SubElement(devices, "emulator").text = "/usr/bin/qemu-system-x86_64"
    ET.SubElement(devices, "controller", type="scsi", model="virtio-scsi")

    # Hardware watchdog to prevent silent guest kernel hangs during nested virt pause/resume
    ET.SubElement(devices, "watchdog", model="i6300esb", action="reset")

    # Root disk — auto-detect LVM block / Ceph RBD / legacy file
    _build_boot_disk_element(devices, disk_path, root_max_iops, root_max_throughput, root_encryption_secret)

    # Config drive: an ISO on a CD-ROM, or a vfat image on a disk (virtio: QEMU has no read-only IDE disk)
    vfat = str(seed_iso).endswith(".vfat")
    seed = ET.SubElement(devices, "disk", type="file", device="disk" if vfat else "cdrom")
    ET.SubElement(seed, "driver", name="qemu", type="raw")
    ET.SubElement(seed, "source", file=str(seed_iso))
    ET.SubElement(seed, "target", dev="vda" if vfat else "hda", bus="virtio" if vfat else "ide")
    ET.SubElement(seed, "readonly")

    for tap, mac in [(tap_name, mac_address), *(extra_interfaces or [])]:  # (tap, MAC) of each port, primary first
        iface = ET.SubElement(devices, "interface", type="ethernet")
        ET.SubElement(iface, "mac", address=mac)
        ET.SubElement(iface, "target", dev=tap, managed="no")
        ET.SubElement(iface, "model", type="virtio")

    # Serial console — target type="serial" port 0 so virsh console attaches to ttyS0
    instance_dir = Path(seed_iso).parent
    console_log_path = instance_dir / "console.log"

    console = ET.SubElement(devices, "console", type="pty")
    ET.SubElement(console, "target", type="serial", port="0")
    ET.SubElement(console, "log", file=str(console_log_path), append="on")

    # virtio-balloon for better memory management
    ET.SubElement(devices, "memballoon", model="virtio")

    ET.SubElement(devices, "graphics", type="vnc", port="-1", autoport="yes", listen="127.0.0.1")
    return ET.tostring(domain, encoding="unicode")




def connect():
    if libvirt is None:
        raise RuntimeError("libvirt-python is not installed")
    conn = libvirt.open(LIBVIRT_URI)
    if conn is None:
        raise RuntimeError(f"failed to connect to libvirt URI {LIBVIRT_URI}")
    return conn


# Map libvirt's VIR_DOMAIN_* state ints to the reduced set this driver reports.
# (state ints: 0=NOSTATE 1=RUNNING 2=BLOCKED 3=PAUSED 4=SHUTDOWN 5=SHUTOFF
#  6=CRASHED 7=PMSUSPENDED)
_LIBVIRT_STATE_MAP = {
    1: "RUNNING",
    2: "RUNNING",   # blocked-on-resource still counts as running for our purposes
    3: "PAUSED",
    4: "SHUTOFF",   # in the middle of shutting down
    5: "SHUTOFF",
    6: "SHUTOFF",   # crashed
    7: "PAUSED",    # suspended-to-RAM by the host
}


def _has_managed_save(domain) -> bool:
    try:
        return bool(domain.hasManagedSaveImage(0))
    except Exception:  # best-effort: if libvirt cannot say, the domain is reported shut off as before
        return False


def get_all_domain_states() -> dict[str, str]:
    """Snapshot every domain known to this hypervisor: {domain_name: state}.

    ``state`` is one of ``RUNNING`` / ``PAUSED`` / ``SUSPENDED`` / ``SHUTOFF``.
    A domain that is not running and has no managed save shows up as ``SHUTOFF``;
    one that was suspended to disk (``suspend_to_disk``) is shut off as far as
    libvirt is concerned, but holds a managed save and shows up as ``SUSPENDED``.
    Only a domain absent from this dict is truly "MISSING" from the hypervisor
    (undefined, e.g. after ``virsh undefine`` or a destroyed transient domain).

    Used by the power-state reconciliation loop; never raises — callers should
    treat an empty dict + logged warning as "hypervisor unreachable, skip sync".
    """
    if libvirt is None:
        raise RuntimeError("libvirt-python is not installed")
    conn = connect()
    try:
        states: dict[str, str] = {}
        for domain in conn.listAllDomains():
            state_id, _reason = domain.state()
            state = _LIBVIRT_STATE_MAP.get(state_id, "SHUTOFF")
            if state == "SHUTOFF" and _has_managed_save(domain):
                state = "SUSPENDED"
            states[domain.name()] = state
        return states
    finally:
        conn.close()


INSIDE = "shut down from inside"
_STOP_REASONS = {1: INSIDE, 2: "destroyed", 3: "crashed", 4: "migrated", 5: "saved", 6: "failed to start", 7: "put back to a snapshot"}


def stop_reason(name: str) -> str:
    """Why a domain that is shut off stopped. "unknown" as well after a restart of the node or of libvirtd."""
    try:
        conn, domain = lookup(name)
    except Exception:  # best-effort: it is not defined any more
        return "gone"
    try:
        return _STOP_REASONS.get(domain.state()[1], "unknown")
    except Exception:  # best-effort: only for the message
        return "unknown"
    finally:
        conn.close()


def get_domain_raw_counters(name: str, tap_name: str | None, disk_target: str = "sda") -> dict | None:
    """Read the current instantaneous hypervisor counters for one domain.

    Returns raw cumulative counters (not rates) — the caller is responsible for
    diffing two samples over the elapsed wall-clock time to get CPU %, bytes/sec,
    and IOPS. Returns None if the domain isn't running (no live stats to read).

    Fields:
      cpu_time_ns   — cumulative CPU time in nanoseconds (domain.info()[4])
      nr_vcpus      — number of vCPUs, needed to normalize CPU time into a 0-100% figure
      mem_total_kb  — max/allocated memory (KB)
      mem_used_kb   — actual guest memory in use (KB), from memoryStats() 'available'-'unused'
      net_rx_bytes / net_tx_bytes / net_rx_packets / net_tx_packets — cumulative, from interfaceStats
      disk_read_bytes / disk_write_bytes / disk_read_req / disk_write_req — cumulative, from blockStats
      timestamp     — time.monotonic() at sample time, for rate calculation
    """
    if libvirt is None:
        raise RuntimeError("libvirt-python is not installed")
    import time as _time
    conn, domain = lookup(name)
    try:
        if not domain.isActive():
            return None

        # virDomainGetInfo() returns (state, maxMem, memory, nrVirtCpu, cpuTime).
        _state, max_mem_kb, current_mem_kb, nr_vcpus, cpu_time_ns = domain.info()

        mem_used_kb = current_mem_kb
        try:
            stats = domain.memoryStats()
            # 'available' and 'unused' are only reported when the guest has the
            # virtio balloon driver + qemu-guest-agent; fall back to domain.info().
            if "available" in stats and "unused" in stats:
                mem_used_kb = stats["available"] - stats["unused"]
            elif "rss" in stats:
                mem_used_kb = stats["rss"]
        except Exception as exc:
            log.debug("memory stats unavailable: %s", exc)

        net_rx_bytes = net_tx_bytes = net_rx_packets = net_tx_packets = 0
        if tap_name:
            try:
                rx_bytes, rx_packets, _rx_errs, _rx_drop, tx_bytes, tx_packets, _tx_errs, _tx_drop = \
                    domain.interfaceStats(tap_name)
                net_rx_bytes, net_tx_bytes = rx_bytes, tx_bytes
                net_rx_packets, net_tx_packets = rx_packets, tx_packets
            except Exception as exc:
                log.debug("interface stats unavailable: %s", exc)

        disk_read_req = disk_read_bytes = disk_write_req = disk_write_bytes = 0
        try:
            read_req, read_bytes, write_req, write_bytes, _errs = domain.blockStats(disk_target)
            disk_read_req, disk_read_bytes = read_req, read_bytes
            disk_write_req, disk_write_bytes = write_req, write_bytes
        except Exception as exc:
            log.debug("block stats unavailable: %s", exc)

        return {
            "cpu_time_ns": cpu_time_ns,
            "nr_vcpus": nr_vcpus,
            "mem_total_kb": max_mem_kb,
            "mem_used_kb": mem_used_kb,
            "net_rx_bytes": net_rx_bytes,
            "net_tx_bytes": net_tx_bytes,
            "net_rx_packets": net_rx_packets,
            "net_tx_packets": net_tx_packets,
            "disk_read_bytes": disk_read_bytes,
            "disk_write_bytes": disk_write_bytes,
            "disk_read_req": disk_read_req,
            "disk_write_req": disk_write_req,
            "timestamp": _time.monotonic(),
        }
    finally:
        conn.close()


# qemu refuses to start on a disk file another process holds open for write. For a volume on NFS that includes the
# qemu of a node that has just died: the NFSv4 server keeps its lock until the client's lease runs out (about 90 s).
# An evacuation therefore tries again for this many seconds, every START_LOCK_RETRY seconds, before it fails.
START_LOCK_WAIT = int(os.getenv("COMPUTE_START_LOCK_WAIT", "150"))
START_LOCK_RETRY = 5


def _image_locked(exc: Exception) -> bool:
    return "Is another process using the image" in str(exc)


def define(xml: str) -> None:
    """Define a persistent domain without starting it: a stopped server rebuilt on another node stays off until started."""
    conn = connect()
    try:
        if conn.defineXML(xml) is None:
            raise RuntimeError("libvirt defineXML returned no domain")
    finally:
        conn.close()


def define_and_start(xml: str) -> None:
    conn = connect()
    try:
        domain = conn.defineXML(xml)
        if domain is None:
            raise RuntimeError("libvirt defineXML returned no domain")
        end = time.monotonic() + START_LOCK_WAIT
        while True:
            try:
                domain.create()
                return
            except Exception as exc:
                if not _image_locked(exc) or time.monotonic() + START_LOCK_RETRY >= end:
                    raise
                log.warning("disk of a domain is locked by another process; starting again in %ss: %s",
                            START_LOCK_RETRY, str(exc).splitlines()[-1][:160])
                time.sleep(START_LOCK_RETRY)
    finally:
        conn.close()


def lookup(name: str):
    conn = connect()
    try:
        return conn, conn.lookupByName(name)
    except Exception:
        conn.close()
        raise


class MigrationError(RuntimeError):
    """A live migration did not complete: libvirt failed it, or it ran past its timeout and was aborted.

    `still_running` is True when the migration call had not returned 30 s after abortJob: libvirt may still finish the
    move, so nobody can tell yet where the guest will run. `job_started` is False when migrateToURI3 was never called,
    so the guest cannot have moved (a domain missing from this node then did not go to the target)."""

    def __init__(self, message: str, *, still_running: bool = False, job_started: bool = True):
        super().__init__(message)
        self.still_running = still_running
        self.job_started = job_started


def uri_host(host: str) -> str:
    """`host` as it goes into a URI: an IPv6 literal in brackets (tcp://[fd00::2], qemu+ssh://root@[fd00::2]/system),
    anything else (a name, an IPv4 address, a value already in brackets) as it is."""
    if host.startswith("["):
        return host
    try:
        if ipaddress.ip_address(host).version == 6:
            return f"[{host}]"
    except ValueError:  # a host name
        pass
    return host


def domain_state(name: str) -> str | None:
    """State of one domain on this node (RUNNING, PAUSED, SHUTOFF, SUSPENDED), or None when libvirt has no such
    domain. Any other libvirt error is raised: the caller cannot tell whether the domain is here."""
    conn = connect()
    try:
        try:
            domain = conn.lookupByName(name)
        except Exception as exc:
            code = getattr(exc, "get_error_code", lambda: None)()
            if code == getattr(libvirt, "VIR_ERR_NO_DOMAIN", 42):
                return None
            raise
        state = _LIBVIRT_STATE_MAP.get(domain.state()[0], "SHUTOFF")
        if state == "SHUTOFF" and _has_managed_save(domain):
            state = "SUSPENDED"
        return state
    finally:
        conn.close()


def active_job(name: str) -> bool:
    """True when the domain has a libvirt job running (a migration, for one)."""
    conn, domain = lookup(name)
    try:
        return domain.jobInfo()[0] != getattr(libvirt, "VIR_DOMAIN_JOB_NONE", 0)
    finally:
        conn.close()


def abort_job(name: str) -> None:
    """Ask libvirt to abort the domain's running job. Returns at once; the job may take a moment to end."""
    conn, domain = lookup(name)
    try:
        domain.abortJob()
    finally:
        conn.close()


# How often migrate_domain looks at the running job. Tests shorten it.
_MIGRATION_POLL_SECONDS = 1.0
# migrateSetMaxDowntime usually fails until the job has started, so a failure is only warned about (once) when it has
# kept failing for this long. Tests shorten it.
_DOWNTIME_WARN_SECONDS = 10.0


def rewrite_disk_sources(xml: str, mapping: dict[str, str]) -> str:
    """Replace the <source dev=...> / <source file=...> of every disk whose current value is a key of `mapping`.
    Other disks, including network (RBD) disks, are left as they are."""
    root = ET.fromstring(xml)
    for source in root.findall("./devices/disk/source"):
        for attr in ("dev", "file"):
            current = source.get(attr)
            if current is not None and current in mapping:
                source.set(attr, mapping[current])
    return ET.tostring(root, encoding="unicode")


def ceph_secret_uuid() -> str:
    """UUID of the libvirt secret that holds the cephx key on THIS node (CEPH_SECRET_UUID), or '' when none is set.
    cloudx-setup-ceph-secret makes a different one on every node."""
    return os.getenv("CEPH_SECRET_UUID", "").strip()


def rewrite_ceph_secret(xml: str, uuid: str | None) -> str:
    """Point the cephx <auth><secret type='ceph'> of every disk at `uuid`, the secret of the node the guest moves to.
    The domain XML names the secret of the node it runs on and libvirt starts the guest on the target with that
    exact UUID, which fails there ("Secret not found") when the target's secret has another one. The <auth> is under
    <disk> as CloudX writes it, or under <source> where libvirt puts it after a blockCopy pivot onto an RBD image.
    Returns `xml` itself when there is nothing to change (no UUID given, or every RBD disk already names it)."""
    if not uuid:
        return xml
    root = ET.fromstring(xml)
    changed = False
    for secret in root.findall("./devices/disk/auth/secret") + root.findall("./devices/disk/source/auth/secret"):
        if secret.get("type") == "ceph" and secret.get("uuid") != uuid:
            secret.set("uuid", uuid)
            changed = True
    return ET.tostring(root, encoding="unicode") if changed else xml


def domain_xml_for_migration(name: str) -> str:
    conn, domain = lookup(name)
    try:
        return domain.XMLDesc(getattr(libvirt, "VIR_DOMAIN_XML_MIGRATABLE", 8))
    finally:
        conn.close()


def migrate_domain(name: str, dest_uri: str, dest_xml: str, *, timeout: int, bandwidth_mbps: int,
                   max_downtime_ms: int, auto_converge: bool, migration_host: str | None = None, tls: bool = False) -> None:
    """Live-migrate the running domain to `dest_uri` (peer to peer) using `dest_xml` as its definition there.
    Blocks until it completes; raises MigrationError if libvirt fails it or `timeout` seconds pass (the job is aborted).

    `migration_host` is the destination's address for the memory stream (QEMU, ports 49152-49215); without it the
    destination libvirt offers tcp://<its own hostname>, which may resolve to another network."""
    # The fallbacks are libvirt's own values (libvirt-domain.h), so a libvirt-python without a name still works.
    flags = (getattr(libvirt, "VIR_MIGRATE_LIVE", 1) | getattr(libvirt, "VIR_MIGRATE_PEER2PEER", 2)
             | getattr(libvirt, "VIR_MIGRATE_PERSIST_DEST", 8) | getattr(libvirt, "VIR_MIGRATE_UNDEFINE_SOURCE", 16)
             | getattr(libvirt, "VIR_MIGRATE_ABORT_ON_ERROR", 4096))
    if auto_converge:
        flags |= getattr(libvirt, "VIR_MIGRATE_AUTO_CONVERGE", 8192)
    if tls:  # QEMU encrypts the memory stream with the certificates in /etc/pki/qemu (cloudx-manage tls libvirt enable)
        flags |= getattr(libvirt, "VIR_MIGRATE_TLS", 65536)
    params = {getattr(libvirt, "VIR_MIGRATE_PARAM_DEST_XML", "destination_xml"): dest_xml}
    if migration_host:
        params[getattr(libvirt, "VIR_MIGRATE_PARAM_URI", "migrate_uri")] = f"tcp://{uri_host(migration_host)}"
    if bandwidth_mbps > 0:
        # bandwidth_mbps is megabits per second; libvirt's parameter is MiB/s (rounded, at least 1 so a small value is not "unlimited")
        params[getattr(libvirt, "VIR_MIGRATE_PARAM_BANDWIDTH", "bandwidth")] = max(1, round(bandwidth_mbps * 1_000_000 / 8 / 2**20))

    conn, domain = lookup(name)
    outcome: dict[str, BaseException] = {}
    called = threading.Event()  # migrateToURI3 was entered: from then on the guest may have moved

    def run_migration():
        called.set()
        try:
            domain.migrateToURI3(dest_uri, params, flags)
        except BaseException as exc:  # reported to the caller below
            outcome["error"] = exc

    worker = threading.Thread(target=run_migration, name=f"migrate-{name}", daemon=True)
    try:
        deadline = time.monotonic() + timeout
        downtime_set = downtime_warned = False
        started = time.monotonic()
        worker.start()
        try:  # usually too early (the job has not started); the loop below retries
            domain.migrateSetMaxDowntime(max_downtime_ms)
            downtime_set = True
        except Exception as exc:
            log.debug("%s: migrateSetMaxDowntime not accepted yet: %s", name, exc)
        while worker.is_alive():
            worker.join(_MIGRATION_POLL_SECONDS)
            if not worker.is_alive():
                break
            if not downtime_set:
                try:
                    domain.migrateSetMaxDowntime(max_downtime_ms)
                    downtime_set = True
                except Exception as exc:  # the job may not have started yet; try again on the next tick
                    if not downtime_warned and time.monotonic() - started >= _DOWNTIME_WARN_SECONDS:
                        # once: the migration runs with libvirt's own max downtime until a retry succeeds
                        log.warning("%s: migrateSetMaxDowntime(%s ms) still not accepted after %.0f s: %s; retrying "
                                    "while the migration runs", name, max_downtime_ms, time.monotonic() - started, exc)
                        downtime_warned = True
                    else:
                        log.debug("%s: migrateSetMaxDowntime not accepted yet: %s", name, exc)
            try:
                info = domain.jobInfo()
                log.debug("%s: migration job %s, %s of %s bytes of memory remaining", name, info[0], info[8], info[6])
            except Exception as exc:
                log.debug("%s: jobInfo failed: %s", name, exc)
            if time.monotonic() >= deadline:
                try:
                    domain.abortJob()
                except Exception as exc:
                    log.warning("%s: abortJob failed: %s", name, exc)
                worker.join(30)
                if worker.is_alive():
                    log.warning("%s: the migration call is still running 30 s after abortJob", name)
                    raise MigrationError(f"timed out after {timeout} s; the migration call is still running after "
                                         "abortJob", still_running=True, job_started=called.is_set())
                if "error" not in outcome:
                    # it finished between the deadline and the abort: the domain is already on the destination
                    log.info("%s: the migration completed as the timeout was reached; treating it as a success", name)
                    return
                raise MigrationError(f"timed out after {timeout} s", job_started=called.is_set())
        if "error" in outcome:
            raise MigrationError(str(outcome["error"]), job_started=called.is_set()) from outcome["error"]
    finally:
        try:  # a close that fails must not turn a completed migration into an error (the caller would call it unclear)
            conn.close()
        except Exception as exc:
            log.debug("%s: closing the libvirt connection after the migration failed: %s", name, exc)


def _ensure_unmanaged_taps(domain) -> None:
    """Recreate the tap devices a host reboot removed; libvirt refuses to start a managed='no' interface without one."""
    for target in ET.fromstring(domain.XMLDesc(0)).findall("./devices/interface/target"):
        if target.get("managed") == "no" and target.get("dev"):
            network_manager.ensure_tap(target.get("dev"))


def start(name: str) -> None:
    conn, domain = lookup(name)
    try:
        if not domain.isActive():
            _ensure_unmanaged_taps(domain)
            domain.create()
    finally:
        conn.close()


def hard_reboot(name: str) -> bool:
    """Power-cycle a domain: destroy it if it runs and start it again from the definition libvirt holds. That definition
    has the NICs and disks added after the server was created (attach_interface and attach_disk write to the persistent
    config), which the domain.xml saved at creation does not. False when libvirt has no such domain, so the caller can
    define it again from something else."""
    conn = connect()
    try:
        try:
            domain = conn.lookupByName(name)
        except Exception as exc:
            log.info("domain %s is not defined: %s", name, exc)
            return False
        if domain.isActive():
            domain.destroy()
        if domain.hasManagedSaveImage(0):  # a suspended domain would resume from it instead of booting
            domain.managedSaveRemove(0)
        _ensure_unmanaged_taps(domain)
        domain.create()
        return True
    finally:
        conn.close()


# How long a stop waits for the guest to power off before the domain is destroyed (Nova's default is 60 as well).
STOP_SHUTDOWN_WAIT = int(os.getenv("STOP_SHUTDOWN_WAIT", "60"))


def stop(name: str, force: bool = False) -> None:
    """Power the guest off and return when the domain is off. Returning earlier let the power-state loop see a running
    domain under a SHUTOFF record, set ACTIVE, and have auto-recovery start the domain the user had just stopped.
    With `force` the guest is not asked."""
    conn, domain = lookup(name)
    try:
        if domain.isActive():
            domain.destroy() if force else _shut_down(domain, STOP_SHUTDOWN_WAIT)
    finally:
        conn.close()


def reboot(name: str) -> None:
    conn, domain = lookup(name)
    try:
        domain.reboot()
    finally:
        conn.close()


_BY_PATH = re.compile(r"/dev/disk/by-path/ip-(\S+?)-iscsi-(\S+)-lun-\d+\Z")

def iscsi_sessions_from_xml(xml: str) -> list[tuple[str, str]]:
    """(portal, target iqn) of every cross-node iSCSI disk of a domain (they are plain by-path block disks)."""
    found = []
    for src in ET.fromstring(xml).findall("./devices/disk/source"):
        m = _BY_PATH.match(src.attrib.get("dev", ""))
        if m:
            found.append((m.group(1), m.group(2)))
    return found

def iscsi_sessions(name: str) -> list[tuple[str, str]]:
    conn = connect()
    try:
        return iscsi_sessions_from_xml(conn.lookupByName(name).XMLDesc(0))
    finally:
        conn.close()

def interface_taps_from_xml(xml: str) -> list[str]:
    """Tap devices of a domain: the target of each ethernet interface (CloudX plugs every port of a server that way)."""
    return [t.attrib["dev"] for t in ET.fromstring(xml).findall("./devices/interface[@type='ethernet']/target") if t.attrib.get("dev")]

def interface_taps(name: str) -> list[str]:
    conn = connect()
    try:
        return interface_taps_from_xml(conn.lookupByName(name).XMLDesc(0))
    finally:
        conn.close()

def delete(name: str) -> None:
    conn = connect()
    try:
        try:
            domain = conn.lookupByName(name)
        except Exception as exc:
            log.info("domain %s not found, nothing to delete: %s", name, exc)
            return
        if domain.isActive():
            domain.destroy()
        try:
            flags = getattr(libvirt, "VIR_DOMAIN_UNDEFINE_MANAGED_SAVE", 1) | getattr(libvirt, "VIR_DOMAIN_UNDEFINE_NVRAM", 4)
            domain.undefineFlags(flags)
        except Exception as exc:
            log.info("undefineFlags unsupported, using plain undefine: %s", exc)
            domain.undefine()
    finally:
        conn.close()


def disk_device_xml(path: str | Path, target_dev: str = "sdb", disk_format: str = "auto", bus: str = "scsi",
                    max_iops: int | None = None, max_throughput: int | None = None,
                    encryption_secret: str | None = None, serial: str | None = None) -> str:
    """Build libvirt disk XML for a data volume. `max_iops` and `max_throughput` (MB/s) become an <iotune> on a block or file disk.
    `serial` is what the guest reads as the serial number of the disk.

    Detects path type automatically:
      /dev/... → block device (LVM)       — type=raw, io=native
      rbd:...  → Ceph RBD network disk    — type=raw, protocol=rbd
      other    → file disk (legacy qcow2) — type=qcow2
    """
    path_type = _disk_path_type(path)

    if path_type == "block":
        disk = ET.Element("disk", type="block", device="disk")
        ET.SubElement(disk, "driver", name="qemu", type="raw", cache="none", io="native")
        _add_encryption(ET.SubElement(disk, "source", dev=str(path)), encryption_secret)
        ET.SubElement(disk, "target", dev=target_dev, bus=bus)
        if bus == "scsi" and target_dev.startswith("sd") and len(target_dev) == 3:
            unit = str(ord(target_dev[-1]) - ord("a"))
            ET.SubElement(disk, "address", type="drive", controller="0", bus="0", target="0", unit=unit)
        _add_iotune(disk, max_iops, max_throughput)

    elif path_type == "rbd":
        disk = _rbd_disk_element(None, path, target_dev, bus, encryption_secret)

    else:
        # Legacy file
        fmt = disk_format if disk_format != "auto" else "qcow2"
        disk = ET.Element("disk", type="file", device="disk")
        ET.SubElement(disk, "driver", name="qemu", type=fmt, cache="none")
        _add_encryption(ET.SubElement(disk, "source", file=str(path)), encryption_secret)
        ET.SubElement(disk, "target", dev=target_dev, bus=bus)
        if bus == "scsi" and target_dev.startswith("sd") and len(target_dev) == 3:
            unit = str(ord(target_dev[-1]) - ord("a"))
            ET.SubElement(disk, "address", type="drive", controller="0", bus="0", target="0", unit=unit)
        _add_iotune(disk, max_iops, max_throughput)

    if serial:
        ET.SubElement(disk, "serial").text = serial
    return ET.tostring(disk, encoding="unicode")


def attach_disk(name: str, path: str | Path, target_dev: str = "sdb", disk_format: str = "auto", bus: str = "scsi",
                max_iops: int | None = None, max_throughput: int | None = None,
                encryption_secret: str | None = None, serial: str | None = None) -> None:
    conn, domain = lookup(name)
    try:
        xml = disk_device_xml(path, target_dev, disk_format, bus, max_iops, max_throughput, encryption_secret, serial)
        flags = getattr(libvirt, "VIR_DOMAIN_AFFECT_CONFIG", 2)
        if domain.isActive():
            flags |= getattr(libvirt, "VIR_DOMAIN_AFFECT_LIVE", 1)
        domain.attachDeviceFlags(xml, flags)
    finally:
        conn.close()


class MigrationCancelled(MigrationError):
    """The copy was cancelled on request before the pivot: the guest stays on the old volume, as after any failure before it."""


class AfterPivotError(MigrationError):
    """Something failed after the pivot was asked for: the guest may already be writing to the new volume, so the caller must
    not delete it (and must not delete the old one either, the saved definition may still name it)."""


PIVOT_WAIT_SECONDS = 120
BLOCK_COPY_REUSE_EXT = 2   # VIR_DOMAIN_BLOCK_COPY_REUSE_EXT (1 << 1; 1 is SHALLOW): the destination exists (block-store made it)
BLOCK_COPY_TRANSIENT_JOB = 4  # VIR_DOMAIN_BLOCK_COPY_TRANSIENT_JOB (1 << 2, libvirt >= 8.2; 8 is SYNCHRONOUS_WRITES): without it a persistent domain is refused ("domain is not transient")
BLOCK_JOB_ABORT_PIVOT = 2  # VIR_DOMAIN_BLOCK_JOB_ABORT_PIVOT: switch the guest to the copy


def disk_source(name: str, target_dev: str) -> str | None:
    """What the domain opens the disk `target_dev` at: a device or file path, `rbd:pool/image`, or None."""
    conn, domain = lookup(name)
    try:
        xml = domain.XMLDesc(0)
    finally:
        conn.close()
    for disk in ET.fromstring(xml).findall("./devices/disk"):
        target, source = disk.find("target"), disk.find("source")
        if target is None or source is None or target.get("dev") != target_dev:
            continue
        if source.get("protocol") == "rbd":
            return f"rbd:{source.get('name')}"
        return source.get("dev") or source.get("file")
    return None


def disk_size(name: str, target_dev: str) -> int:
    """Bytes the running guest sees of its disk `target_dev` (of an encrypted one: without the LUKS header)."""
    conn, domain = lookup(name)
    try:
        return int(domain.blockInfo(target_dev, 0)[0])
    finally:
        conn.close()


def _is_encrypted(domain, target_dev: str) -> bool:
    for disk in ET.fromstring(domain.XMLDesc(0)).findall("./devices/disk"):
        target = disk.find("target")
        if target is not None and target.get("dev") == target_dev:
            return disk.find(".//encryption") is not None
    return False


def copy_destination_xml(path: str | Path, encryption_secret: str | None = None) -> str:
    """The <disk> blockCopy takes for its destination: the new volume as a block device, an RBD image or a
    qcow2 file (NFS), with no <target>."""
    path_type = _disk_path_type(path)
    if path_type == "block":
        disk = ET.Element("disk", type="block")
        ET.SubElement(disk, "driver", name="qemu", type="raw", cache="none", io="native")
        _add_encryption(ET.SubElement(disk, "source", dev=str(path)), encryption_secret)
    elif path_type == "rbd":
        disk = _rbd_disk_element(None, path, "sdz", "scsi", encryption_secret)
        disk.remove(disk.find("target"))
        disk.attrib.pop("device", None)
    elif Path(path).suffix == ".qcow2":
        disk = ET.Element("disk", type="file")
        ET.SubElement(disk, "driver", name="qemu", type="qcow2", cache="none")
        _add_encryption(ET.SubElement(disk, "source", file=str(path)), encryption_secret)
    else:
        raise MigrationError(f"cannot copy a disk to {path}: only block devices, RBD images and qcow2 files are supported")
    return ET.tostring(disk, encoding="unicode")


def _dac_image_ids(domain_xml: str) -> tuple[int, int] | None:
    """(uid, gid) of the domain's DAC image label (`<seclabel model='dac'><imagelabel>+64055:+993`, names also accepted), or None."""
    for seclabel in ET.fromstring(domain_xml).findall("seclabel"):
        if seclabel.get("model") != "dac":
            continue
        label = (seclabel.findtext("imagelabel") or "").strip()
        user, _, group = label.partition(":")
        if not user or not group:
            return None
        try:
            return (int(user.lstrip("+")) if user.startswith("+") else pwd.getpwnam(user).pw_uid,
                    int(group.lstrip("+")) if group.startswith("+") else grp.getgrnam(group).gr_gid)
        except (KeyError, ValueError):
            return None
    return None


def _give_to_domain(domain, path: str | Path) -> None:
    """Hand a block device over to the domain's DAC user before it becomes the target of a copy. On the lab, libvirt 10 refused a
    fresh iSCSI device that was still root:disk ("Setting different DAC user or group on ... which is already in use") and
    accepted it once it already carried the domain's image label. Why it objects is not known; this is the workaround."""
    ids = _dac_image_ids(domain.XMLDesc(0))
    if ids is None:
        return
    device = os.path.realpath(path)
    try:
        os.chown(device, *ids)
    except OSError as exc:
        raise MigrationError(f"cannot give {path} to the guest's user {ids[0]}:{ids[1]}: {exc}") from exc


BLOCK_JOB_TYPE_COPY = 2   # virDomainBlockJobType: PULL 1, COPY 2, COMMIT 3, ACTIVE_COMMIT 4


def _clear_stale_copy(domain, target_dev: str, name: str) -> None:
    """A worker that died mid-copy leaves its mirror job running (the message is delivered again when the worker is back, and
    blockCopy refuses a disk that has a job). A copy job is ours to cancel and the guest keeps its disk; any other job is not."""
    info = domain.blockJobInfo(target_dev, 0)
    if not info:
        return
    if info.get("type") != BLOCK_JOB_TYPE_COPY:
        raise MigrationError(f"{target_dev} of {name} has a block job of another kind running (type {info.get('type')}); not touching it")
    log.warning("cancelling a copy of %s on %s that an earlier run left behind", target_dev, name)
    domain.blockJobAbort(target_dev, 0)


def block_copy(name: str, target_dev: str, dest_path: str | Path, *, poll: float = 2.0, timeout: float | None = None,
               max_iops: int | None = None, max_throughput: int | None = None, on_pivot=None, should_stop=None,
               encryption_secret: str | None = None) -> None:
    """Move the running guest's disk `target_dev` to the volume at `dest_path` without stopping it.

    libvirt's blockCopy mirrors the disk to the (existing) destination while the guest keeps writing; once the copy is in
    sync (`cur == end`) the job is pivoted, which makes the guest use the destination, and the saved definition of the domain
    is pointed at it too. A copy that does not catch up in `timeout` seconds, or whose job ends by itself, is an error and the
    guest stays on the old disk (the job is aborted without a pivot). `on_pivot` is called once the copy is in sync, right
    before the pivot; if it raises, there is no pivot. `should_stop` is asked at every poll and once more before `on_pivot`;
    True stops the copy the same way (MigrationCancelled). It is not asked once `on_pivot` has run.
    `encryption_secret`: the destination is a LUKS container this libvirt secret unlocks; an encrypted disk is never copied
    without one.
    """
    conn, domain = lookup(name)
    try:
        if not domain.isActive():
            raise MigrationError(f"domain {name} is not running: a stopped guest has no disk to mirror")
        if not encryption_secret and _is_encrypted(domain, target_dev):
            raise MigrationError(f"{target_dev} of {name} is encrypted: it is not copied to a volume that is not")
        _clear_stale_copy(domain, target_dev, name)
        destination_xml = copy_destination_xml(dest_path, encryption_secret)
        if _disk_path_type(dest_path) == "block":
            _give_to_domain(domain, dest_path)
        domain.blockCopy(target_dev, destination_xml, {}, BLOCK_COPY_REUSE_EXT | BLOCK_COPY_TRANSIENT_JOB)
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            while True:
                info = domain.blockJobInfo(target_dev, 0)
                if not info:
                    raise MigrationError(f"the copy of {target_dev} of {name} ended before it was in sync")
                if should_stop and should_stop():
                    raise MigrationCancelled(f"the copy of {target_dev} of {name} was cancelled")
                if info.get("end") and info.get("cur") == info.get("end"):
                    break
                if deadline is not None and time.monotonic() > deadline:
                    raise MigrationError(f"the copy of {target_dev} of {name} did not catch up in {timeout:.0f}s")
                time.sleep(poll)
            if on_pivot:
                on_pivot()
        except BaseException:
            try:
                domain.blockJobAbort(target_dev, 0)   # keep the old disk; the half-written destination is the caller's to delete
            except Exception as exc:
                log.warning("could not abort the copy of %s on %s: %s", target_dev, name, exc)
            raise
        domain.blockJobAbort(target_dev, BLOCK_JOB_ABORT_PIVOT)
        try:
            pivot_deadline = time.monotonic() + PIVOT_WAIT_SECONDS
            while domain.blockJobInfo(target_dev, 0):   # the pivot finishes a moment after the call returns
                if time.monotonic() > pivot_deadline:
                    raise MigrationError(f"the pivot of {target_dev} of {name} did not finish")
                time.sleep(min(poll, 1.0))
            _set_live_throttle(domain, target_dev, dest_path, max_iops, max_throughput)
            _save_disk(domain, target_dev, dest_path, max_iops, max_throughput, encryption_secret)
        except Exception as exc:
            raise AfterPivotError(str(exc)) from exc
    finally:
        conn.close()


JOB_STATS_COMPLETED = 1   # virDomainGetJobStatsFlags: the job that ended last
JOB_NONE, JOB_COMPLETED = 0, 3   # virDomainJobType


def backup_disk(name: str, target_dev: str, path: str | Path, *, poll: float = 2.0, timeout: float | None = None) -> None:
    """Copy the running guest's disk `target_dev` to a new qcow2 file at `path`; see backup_disks."""
    backup_disks(name, [(target_dev, path)], poll=poll, timeout=timeout)


def backup_disks(name: str, disks: list[tuple[str, str | Path]], *, poll: float = 2.0, timeout: float | None = None,
                 begun=None) -> None:
    """Copy the running guest's disks, each `(target_dev, path)`, to new qcow2 files, all as they are when the one job begins
    (`begun()` is called then): libvirt's push backup saves what the guest overwrites meanwhile. The copy of an encrypted
    disk is encrypted with the same key. A job that does not complete (a guest that stops ends it) is an error and leaves
    no file."""
    paths = [Path(p) for _, p in disks]
    conn, domain = lookup(name)
    try:
        current = {d.find("target").get("dev"): d for d in ET.fromstring(domain.XMLDesc(0)).findall("./devices/disk")
                   if d.find("target") is not None}
        backup = ET.Element("domainbackup", mode="push")
        listed = ET.SubElement(backup, "disks")   # a disk that is not listed is not copied
        for (target_dev, _), path in zip(disks, paths):
            disk = current.get(target_dev)
            if disk is None:
                raise MigrationError(f"{name} has no disk {target_dev}")
            source = disk.find("source")
            if source is not None and source.get("file") == str(path):
                raise MigrationError(f"{path} is the disk {target_dev} of {name} itself")
            copy = ET.SubElement(listed, "disk", name=target_dev, backup="yes", type="file")
            ET.SubElement(copy, "driver", type="qcow2")
            target = ET.SubElement(copy, "target", file=str(path))
            if disk.find(".//encryption") is not None:
                secret = disk.find(".//encryption/secret")
                if secret is None or not secret.get("uuid"):
                    raise MigrationError(f"{target_dev} of {name} is encrypted but names no secret")
                ET.SubElement(ET.SubElement(target, "encryption", format="luks"), "secret", type="passphrase",
                              uuid=secret.get("uuid"))

        try:
            domain.jobStats(JOB_STATS_COMPLETED)   # reading it forgets it: the result read below is this job's
        except Exception as exc:
            log.debug("no earlier job of %s: %s", name, exc)
        for path in paths:
            path.unlink(missing_ok=True)
        domain.backupBegin(ET.tostring(backup, encoding="unicode"), None, 0)
        try:
            if begun:
                begun()
            deadline = None if timeout is None else time.monotonic() + timeout
            while domain.jobStats(0).get("type", JOB_NONE) != JOB_NONE:
                if deadline is not None and time.monotonic() >= deadline:
                    domain.abortJob()
                    raise MigrationError(f"the copy of {', '.join(t for t, _ in disks)} of {name} did not finish in {timeout:.0f}s")
                time.sleep(poll)
            if domain.jobStats(JOB_STATS_COMPLETED).get("type") != JOB_COMPLETED:
                raise MigrationError(f"the copy of {', '.join(t for t, _ in disks)} of {name} did not complete")
        except BaseException:
            for path in paths:
                path.unlink(missing_ok=True)
            raise
    finally:
        conn.close()


def _set_live_throttle(domain, target_dev: str, dest_path: str | Path, max_iops: int | None,
                       max_throughput: int | None) -> None:
    """After a pivot the running guest keeps the <iotune> of the disk it left. Give it the destination's: the volume type's
    limits on an LVM or file disk, none on RBD (Ceph's limits are on the image), as an attach would. A throttle that cannot
    be set is only logged: the guest is on the new volume, and the saved definition has the right limits for its next start."""
    on_rbd = _disk_path_type(dest_path) == "rbd"
    params = {"total_iops_sec": 0 if on_rbd or not max_iops or max_iops < 0 else max_iops,
              "total_bytes_sec": 0 if on_rbd or not max_throughput or max_throughput < 0 else max_throughput * 1024 * 1024}
    try:
        domain.setBlockIoTune(target_dev, params, getattr(libvirt, "VIR_DOMAIN_AFFECT_LIVE", 1))
    except Exception as exc:
        log.warning("could not set the throttle of %s after the switch to %s (it applies from the next start): %s",
                    target_dev, dest_path, exc)


def set_live_throttle(name: str, target_dev: str, path: str | Path, max_iops: int | None = None,
                      max_throughput: int | None = None) -> None:
    """The running guest's throttle of `target_dev` for the disk at `path` (see _set_live_throttle)."""
    conn, domain = lookup(name)
    try:
        _set_live_throttle(domain, target_dev, path, max_iops, max_throughput)
    finally:
        conn.close()


def _save_disk(domain, target_dev: str, path: str | Path, max_iops: int | None, max_throughput: int | None,
               encryption_secret: str | None = None) -> None:
    flags = getattr(libvirt, "VIR_DOMAIN_AFFECT_CONFIG", 2)
    disk_format = "qcow2" if Path(path).suffix == ".qcow2" else "raw"   # an NFS volume is qcow2: as raw the guest would see the container
    domain.updateDeviceFlags(disk_device_xml(path, target_dev, disk_format, "scsi", max_iops, max_throughput, encryption_secret), flags)


def save_disk(name: str, target_dev: str, path: str | Path, max_iops: int | None = None, max_throughput: int | None = None,
              encryption_secret: str | None = None) -> None:
    """Point the saved definition of the domain at `path` for the disk `target_dev` (the running guest is not touched)."""
    conn, domain = lookup(name)
    try:
        _save_disk(domain, target_dev, path, max_iops, max_throughput, encryption_secret)
    finally:
        conn.close()


def set_disk_iotune(name: str, target_dev: str, max_iops: int | None = None, max_throughput: int | None = None) -> None:
    """Change the throttle of a disk that is already attached: live when the domain runs, and in its saved definition.
    A limit that is missing or 0 is set to 0, which libvirt reads as unlimited (`max_throughput` is MB/s)."""
    params = {"total_iops_sec": max_iops if max_iops and max_iops > 0 else 0,
              "total_bytes_sec": max_throughput * 1024 * 1024 if max_throughput and max_throughput > 0 else 0}
    conn, domain = lookup(name)
    try:
        flags = getattr(libvirt, "VIR_DOMAIN_AFFECT_CONFIG", 2)
        if domain.isActive():
            flags |= getattr(libvirt, "VIR_DOMAIN_AFFECT_LIVE", 1)
        domain.setBlockIoTune(target_dev, params, flags)
    finally:
        conn.close()


def detach_disk(name: str, path: str | Path, target_dev: str = "sdb", disk_format: str = "auto", bus: str = "scsi") -> None:
    conn, domain = lookup(name)
    try:
        xml = disk_device_xml(path, target_dev, disk_format, bus)
        flags = getattr(libvirt, "VIR_DOMAIN_AFFECT_CONFIG", 2)
        if domain.isActive():
            flags |= getattr(libvirt, "VIR_DOMAIN_AFFECT_LIVE", 1)
        domain.detachDeviceFlags(xml, flags)
    finally:
        conn.close()



def interface_xml(tap_name: str, mac_address: str) -> str:
    iface = ET.Element("interface", type="ethernet")
    ET.SubElement(iface, "mac", address=mac_address)
    ET.SubElement(iface, "target", dev=tap_name, managed="no")
    ET.SubElement(iface, "model", type="virtio")
    return ET.tostring(iface, encoding="unicode")


def attach_interface(name: str, tap_name: str, mac_address: str) -> None:
    conn, domain = lookup(name)
    try:
        flags = getattr(libvirt, "VIR_DOMAIN_AFFECT_CONFIG", 2)
        if domain.isActive():
            flags |= getattr(libvirt, "VIR_DOMAIN_AFFECT_LIVE", 1)
        domain.attachDeviceFlags(interface_xml(tap_name, mac_address), flags)
    finally:
        conn.close()


def detach_interface(name: str, tap_name: str, mac_address: str) -> None:
    conn, domain = lookup(name)
    try:
        flags = getattr(libvirt, "VIR_DOMAIN_AFFECT_CONFIG", 2)
        if domain.isActive():
            flags |= getattr(libvirt, "VIR_DOMAIN_AFFECT_LIVE", 1)
        domain.detachDeviceFlags(interface_xml(tap_name, mac_address), flags)
    finally:
        conn.close()

def vnc_info(name: str) -> dict:
    conn, domain = lookup(name)
    try:
        root = ET.fromstring(domain.XMLDesc(0))
        graphics = root.find("./devices/graphics[@type='vnc']")
        if graphics is None:
            return {"status": "not-configured"}
        port = graphics.attrib.get("port")
        listen = graphics.attrib.get("listen", "127.0.0.1")
        return {"status": "available" if port and port != "-1" else "auto-assigned", "listen": listen, "port": int(port) if port and port != "-1" else None}
    finally:
        conn.close()


def console_hint(name: str) -> str:
    return f"virsh -c {LIBVIRT_URI} console {name}"


# ── Power state management ─────────────────────────────────────────────────────

def pause(name: str) -> None:
    """Suspend (pause) the VM at the hypervisor level (PAUSED state)."""
    conn, domain = lookup(name)
    try:
        if domain.isActive():
            domain.suspend()
    finally:
        conn.close()


def inject_nmi(name: str) -> None:
    conn, domain = lookup(name)
    try:
        domain.injectNMI(0)
    finally:
        conn.close()


def resume(name: str) -> None:
    """Resume a paused (suspended at hypervisor level) VM."""
    conn, domain = lookup(name)
    try:
        state, _ = domain.state()
        # VIR_DOMAIN_PAUSED = 3
        if state == 3:
            domain.resume()
    finally:
        conn.close()


def suspend_to_disk(name: str) -> None:
    """Save VM state to disk (managed save), similar to OS suspend-to-disk."""
    conn, domain = lookup(name)
    try:
        if domain.isActive():
            domain.managedSave(0)
    finally:
        conn.close()


def resume_from_disk(name: str) -> None:
    """Restore a managed-saved VM (starts from saved state)."""
    conn, domain = lookup(name)
    try:
        if not domain.isActive():
            _ensure_unmanaged_taps(domain)
            domain.create()  # restores from managed save if it exists
    finally:
        conn.close()


# ── Resize ─────────────────────────────────────────────────────────────────────

# How long a running guest gets to answer the ACPI shutdown before a resize that needs a restart destroys it.
RESIZE_SHUTDOWN_WAIT = int(os.getenv("RESIZE_SHUTDOWN_WAIT", "30"))

_UNIT_TO_KIB = {"b": 1 / 1024, "bytes": 1 / 1024, "kib": 1, "k": 1, "mib": 1024, "m": 1024, "gib": 1024 ** 2, "g": 1024 ** 2}


def _max_limits(root: ET.Element) -> tuple[int, int]:
    """(max vCPUs, max memory in KiB) of a domain definition."""
    memory = root.find("memory")
    unit = (memory.get("unit") or "KiB").lower()
    return int(root.findtext("vcpu")), int(int(memory.text) * _UNIT_TO_KIB[unit])


def _redefine_with_limits(conn, domain, root: ET.Element, new_vcpus: int | None, new_ram_mb: int | None):
    """Define the domain again with the new vCPU count and memory as its maximum and its current size."""
    if new_vcpus is not None:
        vcpu = root.find("vcpu")
        vcpu.text = str(new_vcpus)
        vcpu.attrib.pop("current", None)
    if new_ram_mb is not None:
        for tag in ("memory", "currentMemory"):
            element = root.find(tag)
            element.text = str(new_ram_mb)
            element.set("unit", "MiB")
    return conn.defineXML(ET.tostring(root, encoding="unicode"))


def _shut_down(domain, wait: int) -> None:
    """Ask the guest to power off and wait for it, up to `wait` seconds; destroy it when it does not answer. One that is paused hears
    nothing: it goes on first, and when it cannot (its disk gives errors), it is destroyed."""
    if domain.state()[0] == 3:   # VIR_DOMAIN_PAUSED
        domain.resume()
        if domain.state()[0] == 3:
            log.warning("the guest is paused and cannot go on, destroying it")
            domain.destroy()
            return
    domain.shutdown()
    deadline = time.monotonic() + wait
    while domain.isActive() and time.monotonic() < deadline:
        time.sleep(1)
    if domain.isActive():
        log.warning("guest ignored the shutdown for %ss, destroying it", wait)
        domain.destroy()


def resize(name: str, new_vcpus: int | None, new_ram_mb: int | None) -> None:
    """Change the vCPU count and/or memory. Both parameters are optional; pass None to skip.

    Within the maximums the domain was defined with, the change is live (CPU hot-plug, memory balloon). libvirt refuses
    anything above them, so then the persistent definition gets the new values as its limits and a running domain is
    shut down and started again from it."""
    conn, domain = lookup(name)
    try:
        live = getattr(libvirt, "VIR_DOMAIN_AFFECT_LIVE", 1)
        cfg  = getattr(libvirt, "VIR_DOMAIN_AFFECT_CONFIG", 2)
        flags = live | cfg

        root = ET.fromstring(domain.XMLDesc(getattr(libvirt, "VIR_DOMAIN_XML_INACTIVE", 2)))
        max_vcpus, max_kib = _max_limits(root)
        if (new_vcpus or 0) > max_vcpus or (new_ram_mb or 0) * 1024 > max_kib:
            was_active = domain.isActive()
            if was_active:
                _shut_down(domain, RESIZE_SHUTDOWN_WAIT)
            domain = _redefine_with_limits(conn, domain, root, new_vcpus, new_ram_mb)
            if was_active:
                if domain.hasManagedSaveImage(0):
                    domain.managedSaveRemove(0)
                _ensure_unmanaged_taps(domain)
                domain.create()
            return

        if new_vcpus is not None:
            # setVcpusFlags can fail if the guest doesn't support VCPU hotplug;
            # we fall back to config-only so the change takes effect on next boot.
            try:
                domain.setVcpusFlags(new_vcpus, flags)
            except Exception as exc:
                log.info("live vCPU change not possible, applied to the persistent config only: %s", exc)
                domain.setVcpusFlags(new_vcpus, cfg)

        if new_ram_mb is not None:
            ram_kb = new_ram_mb * 1024
            try:
                domain.setMemoryFlags(ram_kb, flags)
            except Exception as exc:
                log.info("live memory change not possible, applied to the persistent config only: %s", exc)
                domain.setMemoryFlags(ram_kb, cfg)
    finally:
        conn.close()


# ── Console log ────────────────────────────────────────────────────────────────

def get_console_log(name: str, lines: int = 50) -> str:
    """Retrieve recent serial console output via libvirt screenshot / log file.

    We configure the VM with <log file="...console.log" append="on"/> on its
    PTY console, so we can just read that log file from the instance directory.
    """
    from shared.proc import run

    from .config import LIBVIRT_URI
    try:
        # Read XML to find the log file path
        result = run(["virsh", "-c", LIBVIRT_URI, "dumpxml", name], check=False, timeout=10)
        if result.returncode != 0:
            return ""
        root = ET.fromstring(result.stdout)
        console_el = root.find("./devices/console[@type='pty']")
        if console_el is not None:
            log_el = console_el.find("log")
            if log_el is not None:
                log_file = log_el.attrib.get("file", "")
                if log_file and Path(log_file).exists():
                    tail = run(["tail", "-n", str(lines), log_file], check=False, timeout=5)
                    return tail.stdout
    except Exception as exc:
        return f"[Error fetching logs: {exc}]"
    return ""


# ── Password injection via QEMU guest agent ────────────────────────────────────

def set_password(name: str, password: str, username: str = "root") -> None:
    """Inject a password via QEMU Guest Agent (requires qemu-guest-agent in VM)."""
    import json as _json
    conn, domain = lookup(name)
    try:
        cmd = _json.dumps({
            "execute": "guest-set-user-password",
            "arguments": {
                "username": username,
                "password": password,
                "crypted": False,
            },
        })
        result = domain.qemuAgentCommand(cmd, 30, 0)
        if result and "error" in _json.loads(result):
            raise RuntimeError(f"guest agent error: {_json.loads(result)['error']}")
    finally:
        conn.close()


# ── Rebuild (re-provision root disk) ──────────────────────────────────────────

def rebuild(name: str, new_disk_path: str, seed_iso: str, tap_name: str,
            mac_address: str, ram_mb: int, vcpus: int,
            extra_interfaces: list[tuple[str, str]] | None = None) -> None:
    """Destroy current domain, swap root disk, redefine and start. `extra_interfaces` are the (tap, MAC) of the other
    ports of a server on several networks: the domain is defined again from scratch, so a NIC left out is gone."""
    conn = connect()
    try:
        try:
            domain = conn.lookupByName(name)
            if domain.isActive():
                domain.destroy()
            try:
                flags = getattr(libvirt, "VIR_DOMAIN_UNDEFINE_MANAGED_SAVE", 1) | getattr(libvirt, "VIR_DOMAIN_UNDEFINE_NVRAM", 4)
                domain.undefineFlags(flags)
            except Exception as exc:
                log.info("undefineFlags unsupported, using plain undefine: %s", exc)
                domain.undefine()
        except Exception as exc:
            log.warning("could not remove the old domain %s before rebuild: %s", name, exc)
        xml = domain_xml(name, ram_mb, vcpus, new_disk_path, seed_iso, tap_name, mac_address, extra_interfaces=extra_interfaces)
        new_domain = conn.defineXML(xml)
        _ensure_unmanaged_taps(new_domain)  # libvirt refuses to start a managed='no' interface whose tap is gone
        new_domain.create()
    finally:
        conn.close()

