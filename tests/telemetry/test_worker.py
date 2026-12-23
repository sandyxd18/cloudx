"""telemetry-worker: what libvirt says becomes samples of servers and volumes."""
import logging
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from services.telemetry_worker.app import main as w

DUMP = """Domain: 'mini-os-vm-s1'
  cpu.time=1000000000
  vcpu.current=2
  balloon.current=524288
  balloon.available=468616
  balloon.usable=421260
  balloon.unused=419128
  balloon.last-update=%d
  balloon.rss=233472
  net.count=2
  net.0.name=tap0
  net.0.rx.bytes=1000
  net.0.rx.pkts=10
  net.0.tx.bytes=2000
  net.0.tx.pkts=20
  net.1.name=tap1
  net.1.rx.bytes=500
  net.1.rx.pkts=5
  net.1.tx.bytes=0
  net.1.tx.pkts=0
  block.count=3
  block.0.name=sda
  block.0.rd.reqs=1
  block.0.rd.bytes=4096
  block.0.wr.reqs=2
  block.0.wr.bytes=8192
  block.1.name=sdb
  block.1.path=/dev/vg/a=b
  block.1.rd.reqs=0
  block.1.rd.bytes=0
  block.1.wr.reqs=0
  block.1.wr.bytes=0
  block.2.name=hda
  block.2.path=/x/seed.iso
  block.2.rd.reqs=99
  block.2.rd.bytes=99999

Domain: 'somebody-elses'
  cpu.time=5
"""
XML = """<domain><devices><disk type='network'><target dev='sda'/></disk><disk type='block' device='disk'><target dev='sdb'/></disk>
<disk type='file' device='cdrom'><target dev='hda'/></disk></devices></domain>"""


@pytest.fixture
def node(monkeypatch):
    """A node with one server of CloudX. `node.stats` is what libvirt counts, `node.run(seconds)` measures that much later."""
    n = SimpleNamespace(mono=1000.0, wall=5_000_000.0, asked=[], got=[], stats=dict(w.parse_domstats(DUMP % 4_999_990)))
    n.servers = [{"id": "s1", "name": "vm", "project_id": "p1", "host": "node1", "libvirt_domain_name": "mini-os-vm-s1"},
                 {"id": "s2", "name": "x", "project_id": "p2", "host": "node2", "libvirt_domain_name": "somebody-elses"}]
    n.volumes = [{"id": "v-root", "project_id": "p1", "server_id": "s1", "device": "sda"}, {"id": "v-data", "project_id": "p9", "server_id": "s1", "device": "sdb"},
                 {"id": "v-other", "project_id": "p1", "server_id": "s2", "device": "sda"}]

    @contextmanager
    def domains():
        yield [w.Domain(name, dict(s), XML, lambda name=name: n.asked.append(name)) for name, s in n.stats.items()]

    def answer(value):
        if value is None:
            raise ConnectionError("refused")
        return value
    monkeypatch.setattr(w, "COMPUTE_HOST", "node1")
    monkeypatch.setattr(w, "_servers", [])
    monkeypatch.setattr(w, "_volumes", [])
    monkeypatch.setattr(w, "rates", w.Rates())
    monkeypatch.setattr(w, "domains", domains)
    monkeypatch.setattr(w, "samples", SimpleNamespace(add=lambda kind, rid, project, metrics, host, at: n.got.append((kind, rid, project, metrics, host, at))))
    monkeypatch.setattr(w.catalog, "url", lambda service: f"http://{service}/")
    monkeypatch.setattr(w.servers, "all_servers", lambda url, **kw: answer(n.servers))
    monkeypatch.setattr(w.requests, "get", lambda url, **kw: SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"volumes": answer(n.volumes)}))
    monkeypatch.setattr(w.time, "monotonic", lambda: n.mono)
    monkeypatch.setattr(w.time, "time", lambda: n.wall)

    def run(seconds=30):
        n.mono += seconds
        n.wall += seconds
        n.got.clear()
        w.collect()
        return {(kind, rid): metrics for kind, rid, _, metrics, *_ in n.got}
    n.run = run
    n.vm = n.stats["mini-os-vm-s1"]
    return n


def test_the_output_of_virsh():
    got = dict(w.parse_domstats(DUMP % 1))
    assert set(got) == {"mini-os-vm-s1", "somebody-elses"}
    s = got["mini-os-vm-s1"]
    assert (s["cpu.time"], s["block.0.name"], s["block.1.path"]) == (1000000000, "sda", "/dev/vg/a=b")


def test_the_first_sample_has_no_rates(node):
    got = node.run()
    assert got == {("server", "s1"): {"memory_total_mb": 512, "memory_host_mb": 228, "memory_used_mb": pytest.approx(46.2, abs=0.1)}}
    assert node.got[0][2] == "p1" and node.got[0][4:] == ("node1", node.wall)


def test_all_disks_and_interfaces_count_but_not_the_cdrom(node):
    node.run()
    node.vm.update({"cpu.time": 1000000000 + 30 * 10 ** 9, "net.0.rx.bytes": 1000 + 300, "net.1.rx.bytes": 500 + 600, "net.1.tx.pkts": 60,
                    "block.0.wr.bytes": 8192 + 3000, "block.1.wr.bytes": 6000, "block.1.rd.reqs": 90, "block.2.rd.bytes": 10 ** 9})
    got = node.run(30)
    s = got["server", "s1"]
    assert s["cpu_percent"] == 50                        # one of two vCPUs
    assert (s["net_rx_bytes"], s["net_tx_packets"]) == (30, 2)
    assert (s["disk_write_bytes"], s["disk_read_iops"], s["disk_read_bytes"]) == (300, 3, 0)
    assert got["volume", "v-root"] == {"volume_read_bytes": 0, "volume_write_bytes": 100, "volume_read_iops": 0, "volume_write_iops": 0}
    assert got["volume", "v-data"]["volume_write_bytes"] == 200 and ("volume", "v-other") not in got
    assert {(rid, project) for kind, rid, project, *_ in node.got if kind == "volume"} == {("v-root", "p1"), ("v-data", "p9")}


def test_a_disk_that_is_added_does_not_count_what_it_did_before(node):
    second = {k: node.vm.pop(k) for k in list(node.vm) if k.startswith("block.1.")}
    node.vm["block.count"] = 1
    node.run()
    node.vm.update({**second, "block.1.wr.bytes": 10 ** 12, "block.count": 3})
    assert node.run()["server", "s1"]["disk_write_bytes"] == 0
    node.vm["block.1.wr.bytes"] += 300
    assert node.run()["server", "s1"]["disk_write_bytes"] == 10
    node.vm["block.count"] = 1                          # and one that is taken away is no negative rate
    assert node.run()["server", "s1"]["disk_write_bytes"] == 0


def test_a_restart_gives_no_negative_rates(node):
    node.run()
    node.vm.update({k: 0 for k in node.vm if k.endswith(("time", "bytes", "reqs", "pkts"))})
    got = node.run()["server", "s1"]
    assert got["cpu_percent"] == 0 and got["disk_write_bytes"] == 0 and got["net_rx_bytes"] == 0


def test_the_guest_is_asked_for_its_memory_when_it_says_nothing(node):
    node.run()
    assert node.asked == []
    got = node.run(400)
    assert "memory_used_mb" not in got["server", "s1"] and got["server", "s1"]["memory_total_mb"] == 512
    assert node.asked == ["mini-os-vm-s1"]
    node.vm["balloon.last-update"] = int(node.wall) + 25
    assert "memory_used_mb" in node.run()["server", "s1"]
    del node.vm["balloon.available"]                    # a guest without the driver
    assert "memory_used_mb" not in node.run()["server", "s1"]


def test_an_api_that_is_away_does_not_change_whose_samples_these_are(node, caplog):
    node.run()
    node.servers = node.volumes = None
    got = node.run()
    assert set(got) == {("server", "s1"), ("volume", "v-root"), ("volume", "v-data")}
    assert "compute-api gives no list" in caplog.text


def test_one_server_that_cannot_be_measured_does_not_stop_the_others(node, caplog):
    node.servers.append({"id": "s3", "name": "y", "project_id": "p1", "host": "node1", "libvirt_domain_name": "broken"})
    node.stats = {"broken": {"block.count": "many"}, **node.stats}
    assert ("server", "s1") in node.run()
    assert "s3 could not be measured" in caplog.text


def test_every_server_when_the_node_has_no_name(node, monkeypatch):
    monkeypatch.setattr(w, "COMPUTE_HOST", "single-node")
    node.vm2 = node.stats["somebody-elses"]
    node.run()
    node.vm2["cpu.time"] += 3 * 10 ** 9
    assert node.run()["server", "s2"] == {"cpu_percent": 10}


def test_the_loop_goes_on_after_a_failure(monkeypatch, caplog):
    turns = []

    def collect():
        turns.append(1)
        raise RuntimeError("libvirtd is down")

    def sleep(seconds):
        if len(turns) == 2:
            raise KeyboardInterrupt
    monkeypatch.setattr(w, "collect", collect)
    monkeypatch.setattr(w, "samples", SimpleNamespace(flush=lambda: turns.append("flush") if len(turns) > 5 else None))
    monkeypatch.setattr(w.time, "sleep", sleep)
    caplog.set_level(logging.WARNING)
    with pytest.raises(KeyboardInterrupt):
        w.main_loop()
    assert caplog.text.count("libvirtd is down") == 2
