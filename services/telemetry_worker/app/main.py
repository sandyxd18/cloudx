"""telemetry-worker: measures the servers of its compute node, and the volumes that they use.

Every SAMPLE_INTERVAL seconds it asks libvirt for the statistics of all running domains, turns the counters into rates per second and
gives them to telemetry-api (shared/samples.py keeps them for a while when it does not answer). The metrics are in shared/meters.py.
"""
from __future__ import annotations

from shared.config import load_service_config

load_service_config("telemetry-worker")

import logging
import os
import time
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from contextlib import contextmanager
from typing import NamedTuple

import requests
from shared import catalog, servers
from shared.internal import internal_headers
from shared.proc import run
from shared.samples import Rates, Samples

try:
    import libvirt
except ImportError:
    libvirt = None   # virsh gives the same statistics

log = logging.getLogger("telemetry-worker")

COMPUTE_HOST = os.getenv("COMPUTE_HOST", "single-node")
SAMPLE_INTERVAL = int(os.getenv("SAMPLE_INTERVAL", "30"))  # seconds
LIBVIRT_URI = os.getenv("LIBVIRT_URI", "qemu:///system")
GUEST_STATS_AGE = 300   # seconds: older statistics of a guest's memory say nothing about now

rates = Rates()
samples = Samples()
_servers: list[dict] = []        # the last answers, for the time that compute-api or block-store-api is away
_volumes: list[dict] = []


# ── What libvirt says ─────────────────────────────────────────────────────────

class Domain(NamedTuple):
    name: str
    stats: dict          # as `virsh domstats` names them: {"cpu.time": 1, "block.0.name": "sda", ...}
    xml: str
    ask_guest: object    # call it to let the guest report its memory every SAMPLE_INTERVAL seconds


def _virsh(*args: str) -> str:
    return run(["virsh", "-c", LIBVIRT_URI, *args], check=False, timeout=30).stdout


def parse_domstats(text: str) -> Iterator[tuple[str, dict]]:
    """The output of `virsh domstats`: (domain, statistics)."""
    for block in text.split("Domain: ")[1:]:
        name, *lines = block.splitlines()
        stats = {}
        for key, sep, value in (line.strip().partition("=") for line in lines):
            if sep:
                stats[key] = int(value) if value.lstrip("-").isdigit() else value
        yield name.strip().strip("'"), stats


@contextmanager
def domains():
    """The running domains of this node."""
    if libvirt is None:
        yield [Domain(name, stats, _virsh("dumpxml", name), lambda name=name: _virsh("dommemstat", name, "--period", str(SAMPLE_INTERVAL), "--live"))
               for name, stats in parse_domstats(_virsh("domstats", "--list-active"))]
        return
    conn = libvirt.open(LIBVIRT_URI)
    try:
        yield [Domain(dom.name(), stats, dom.XMLDesc(), lambda dom=dom: dom.setMemoryStatsPeriod(SAMPLE_INTERVAL, libvirt.VIR_DOMAIN_AFFECT_LIVE))
               for dom, stats in conn.getAllDomainStats(0, libvirt.VIR_CONNECT_GET_ALL_DOMAINS_STATS_ACTIVE)]
    finally:
        conn.close()


# ── Measuring ─────────────────────────────────────────────────────────────────

def disks_of(xml: str) -> set[str]:
    """The devices that hold data: sda, but not a CD-ROM or the cloud-init seed."""
    return {t.get("dev") for d in ET.fromstring(xml).findall("./devices/disk") if d.get("device", "disk") == "disk" and (t := d.find("target")) is not None}


def _devices(stats: dict, kind: str) -> Iterator[tuple[str, dict]]:
    for i in range(int(stats.get(f"{kind}.count", 0))):
        prefix = f"{kind}.{i}."
        yield str(stats.get(prefix + "name", i)), {k[len(prefix):]: v for k, v in stats.items() if k.startswith(prefix)}


def _rates(key: tuple, values: dict, names: dict, now: float) -> dict | None:
    """{metric: rate} of a device, or None when it is new here."""
    got = {metric: rates.rate((*key, metric), values.get(counter, 0), now) for metric, counter in names.items()}
    return None if None in got.values() else got


def _sum(parts: list[dict]) -> dict:
    return {k: sum(p[k] for p in parts) for k in (parts[0] if parts else ())}


DISK = {"read_bytes": "rd.bytes", "write_bytes": "wr.bytes", "read_iops": "rd.reqs", "write_iops": "wr.reqs"}
NET = {"net_rx_bytes": "rx.bytes", "net_tx_bytes": "tx.bytes", "net_rx_packets": "rx.pkts", "net_tx_packets": "tx.pkts"}


def memory(stats: dict, wall: float) -> dict:
    """In MB. libvirt counts in KiB. What the guest uses is only known when it reported lately."""
    out = {"memory_total_mb": stats["balloon.current"] / 1024} if "balloon.current" in stats else {}
    if "balloon.rss" in stats:
        out["memory_host_mb"] = stats["balloon.rss"] / 1024
    free = stats.get("balloon.usable", stats.get("balloon.unused"))   # usable counts caches as free
    if free is not None and "balloon.available" in stats and wall - stats.get("balloon.last-update", 0) <= GUEST_STATS_AGE:
        out["memory_used_mb"] = max(0, stats["balloon.available"] - free) / 1024
    return out


def measure(d: Domain, now: float, wall: float) -> tuple[dict, dict[str, dict]]:
    """The metrics of a server, and those of each of its disks."""
    s, out = d.stats, memory(d.stats, wall)
    if "cpu.time" in s and (busy := rates.rate((d.name, "cpu"), s["cpu.time"], now)) is not None:
        out["cpu_percent"] = min(100.0, busy / 1e9 / max(1, s.get("vcpu.current", 1)) * 100)
    data = disks_of(d.xml)
    disks = {name: got for name, values in _devices(s, "block") if name in data and (got := _rates((d.name, name), values, DISK, now))}
    nets = [got for name, values in _devices(s, "net") if (got := _rates((d.name, name), values, NET, now))]
    out.update({f"disk_{k}": v for k, v in _sum(list(disks.values())).items()})
    out.update(_sum(nets))
    return out, disks


# ── Whose is it ───────────────────────────────────────────────────────────────

def _my_servers() -> dict[str, dict]:
    """{name of the libvirt domain: server} of this node."""
    global _servers
    try:
        _servers = servers.all_servers(catalog.url("compute"), timeout=10)
    except Exception as exc:   # go on with the servers that were there
        log.warning("compute-api gives no list of servers: %s", exc)
    return {s.get("libvirt_domain_name") or s["name"]: s for s in _servers
            if COMPUTE_HOST == "single-node" or not s.get("host") or s["host"] == COMPUTE_HOST}


def _attached_volumes() -> dict[tuple[str, str], dict]:
    """{(server id, device): volume}"""
    global _volumes
    try:
        r = requests.get(f"{catalog.url('volume').rstrip('/')}/internal/volumes/attached", headers=internal_headers(), timeout=10)
        r.raise_for_status()
        _volumes = r.json()["volumes"]
    except Exception as exc:
        log.warning("block-store-api gives no list of attached volumes: %s", exc)
    return {(v["server_id"], v["device"]): v for v in _volumes}


# ── The loop ──────────────────────────────────────────────────────────────────

def collect() -> None:
    """One sample of every server of CloudX that runs here, and of every volume that it uses."""
    mine, volumes = _my_servers(), _attached_volumes()
    with domains() as found:
        now, wall = time.monotonic(), time.time()
        for d in found:
            s = mine.get(d.name)
            if not s:
                continue   # not a server of CloudX, or one that compute-api does not know yet
            try:
                metrics, disks = measure(d, now, wall)
                samples.add("server", s["id"], s["project_id"], metrics, COMPUTE_HOST, wall)
                for device, got in disks.items():
                    if v := volumes.get((s["id"], device)):
                        samples.add("volume", v["id"], v["project_id"], {f"volume_{k}": x for k, x in got.items()}, COMPUTE_HOST, wall)
                if wall - d.stats.get("balloon.last-update", 0) > 2 * SAMPLE_INTERVAL and "balloon.current" in d.stats:
                    d.ask_guest()   # libvirt forgets it when the server starts again
            except Exception as exc:   # one server must not stop the others
                log.warning("server %s could not be measured: %s", s["id"], exc)
    rates.forget(now - 10 * SAMPLE_INTERVAL)


def main_loop() -> None:
    logging.basicConfig(level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
                        format="%(asctime)s [%(name)s] %(levelname)s  %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    log.info("Telemetry Worker started (interval=%ds, host=%s)", SAMPLE_INTERVAL, COMPUTE_HOST)
    while True:
        started = time.monotonic()
        try:
            collect()
        except Exception as exc:
            log.warning("measuring failed: %s", exc)
        samples.flush()
        time.sleep(max(1.0, SAMPLE_INTERVAL - (time.monotonic() - started)))


if __name__ == "__main__":
    main_loop()
