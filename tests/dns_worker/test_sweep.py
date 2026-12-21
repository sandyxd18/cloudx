import importlib
import sys

from shared import dns_names


def worker():
    sys.modules.setdefault("shared.proc", importlib.import_module("shared.proc"))
    return importlib.import_module("services.dns_worker.app.main")


def w(owner, fqdn, ip):
    return {"owner": owner, "fqdn": fqdn, "records": [ip], "type": "A", "scope": "internal"}


def test_sweep_creates_missing_changed_and_removes_orphans():
    m = worker()
    want = [w("server:1", "a.p.internal.cloud.lab", "10.0.0.5"), w("server:2", "b.p.internal.cloud.lab", "10.0.0.6")]
    have = {"server:2": {"fqdn": "b.p.internal.cloud.lab", "records": ["10.0.0.9"]},
            "server:3": {"fqdn": "gone.p.internal.cloud.lab", "records": ["10.0.0.7"]},
            "bucket:9": {"fqdn": "x.s3.cloud.lab", "records": ["1.1.1.1"]}}
    todo, gone = m.sweep(want, have)
    assert [t["owner"] for t in todo] == ["server:1", "server:2"]
    assert gone == ["server:3"]  # buckets are not swept
    assert m.sweep(want, {"server:1": {"fqdn": want[0]["fqdn"], "records": ["10.0.0.5"]},
                          "server:2": {"fqdn": want[1]["fqdn"], "records": ["10.0.0.6"]}}) == ([], [])


def test_register_never_raises(monkeypatch):
    def boom(*a, **k):
        raise dns_names.requests.ConnectionError("down")
    monkeypatch.setattr(dns_names.requests, "post", boom)
    monkeypatch.setattr(dns_names.requests, "delete", boom)
    dns_names.register("floating_ip:1", "p", "1-1-1-1.compute.cloud.lab", "A", ["1.1.1.1"])
    dns_names.unregister("floating_ip:1")



def test_sweep_keeps_the_records_of_a_source_that_could_not_be_read():
    m = worker()
    have = {"load_balancer:1": {"fqdn": "lb-1.elb.cloud.lab", "records": ["1.1.1.1"]},
            "load_balancer_internal:1": {"fqdn": "lb.p.internal.cloud.lab", "records": ["10.0.0.4"]},
            "server:3": {"fqdn": "gone.p.internal.cloud.lab", "records": ["10.0.0.7"]}}
    _, gone = m.sweep([], have, keep_kinds=("load_balancer", "load_balancer_internal"))
    assert gone == ["server:3"]  # a down load balancer API must not wipe the load balancer names
    assert m.sweep([], have)[1] == ["load_balancer:1", "load_balancer_internal:1", "server:3"]


def test_port_names_are_wanted_with_their_networks_domain_and_swept():
    m = worker()
    ports = [{"id": "1", "project_id": "p", "dns_name": "web", "dns_domain": "example.com", "fixed_ip": "10.0.0.5", "ipv6_address": "fd00::5"},
             {"id": "2", "project_id": "p", "dns_name": "db", "dns_domain": None, "fixed_ip": "10.0.0.6"},
             {"id": "3", "project_id": "p", "dns_name": None, "dns_domain": "example.com", "fixed_ip": "10.0.0.7"},
             {"id": "4", "project_id": None, "dns_name": "x", "dns_domain": "example.com", "fixed_ip": "10.0.0.8"}]
    want = m.port_records(ports)
    assert [(w["owner"], w["fqdn"], w["type"], w["records"], w["scope"], w["project_id"]) for w in want] == [
        ("port:1", "web.example.com", "A", ["10.0.0.5"], "user", "p"), ("port_v6:1", "web.example.com", "AAAA", ["fd00::5"], "user", "p")]
    _, gone = m.sweep(want, {o: {"fqdn": "web.example.com", "records": r} for o, r in (("port:1", ["10.0.0.5"]), ("port:9", ["1.1.1.1"]), ("port_v6:9", ["::1"]))})
    assert gone == ["port:9", "port_v6:9"]
