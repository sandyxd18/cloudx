"""What cloudx-metadata-agent asks networking-api: the metadata ports of the networks its guests are on, and the port
that holds an address in one network (so the same address in two networks names two different VMs)."""
import pytest

from tests.networking.test_metadata_port import installed, meta_port
from tests.networking.test_ovn_object_names import ONE, TWO, as_, network, ok

TOKEN = "s3cret"


@pytest.fixture
def api(networking, monkeypatch):
    return installed(networking, monkeypatch)


def vm_port(api, who, net, name, device):
    as_(api, who)
    return ok(api.client.post("/ports", json={"name": name, "network": net["id"], "device_id": device,
                                              "device_owner": "compute:nova"}))


def internal(api, monkeypatch):
    from shared.auth_middleware import require_auth, require_user_or_internal

    monkeypatch.setenv("INTERNAL_TOKEN", TOKEN)
    api.app.dependency_overrides.pop(require_auth, None)
    api.app.dependency_overrides.pop(require_user_or_internal, None)
    return {"X-Internal-Token": TOKEN}


def test_the_same_address_in_two_networks_names_two_ports(api, monkeypatch):
    mine, theirs = network(api, ONE, "a", "10.1.0.0/24"), network(api, TWO, "b", "10.1.0.0/24")
    a, b = vm_port(api, ONE, mine, "a1", "vm-a"), vm_port(api, TWO, theirs, "b1", "vm-b")
    assert a["ip_address"] == b["ip_address"]
    headers = internal(api, monkeypatch)

    got_a = ok(api.client.get("/internal/ports/by-address", params={"network": mine["id"], "ip": a["ip_address"]}, headers=headers))
    got_b = ok(api.client.get("/internal/ports/by-address", params={"network": theirs["id"], "ip": b["ip_address"]}, headers=headers))

    assert (got_a["id"], got_a["device_id"]) == (a["id"], "vm-a")
    assert (got_b["id"], got_b["device_id"]) == (b["id"], "vm-b")


def test_an_address_no_vm_holds_is_not_found(api, monkeypatch):
    net = network(api, ONE)
    headers = internal(api, monkeypatch)
    meta = meta_port(api, net)

    for ip in ("10.1.0.200", meta.ip_address):   # the metadata port itself is no VM either
        r = api.client.get("/internal/ports/by-address", params={"network": net["id"], "ip": ip}, headers=headers)
        assert r.status_code == 404


def test_the_networks_of_the_given_ports_with_their_metadata_port(api, monkeypatch):
    with_vm, without = network(api, ONE, "a", "10.1.0.0/24"), network(api, ONE, "b", "10.2.0.0/24")
    vm = vm_port(api, ONE, with_vm, "a1", "vm-a")
    headers = internal(api, monkeypatch)
    meta = meta_port(api, with_vm)

    got = ok(api.client.post("/internal/metadata/networks",
                             json={"ports": [vm["logical_port_name"], "port-unknown", meta.logical_port_name]}, headers=headers))

    assert got["items"] == [{"network_id": with_vm["id"], "name": meta.logical_port_name, "mac": meta.mac_address,
                             "ip": meta.ip_address, "prefixlen": 24}]
    assert without["id"] not in {i["network_id"] for i in got["items"]}


def test_a_port_named_before_logical_names_is_found_by_its_name(api, monkeypatch):
    net = network(api, ONE)
    vm = vm_port(api, ONE, net, "old-style-port", "vm-old")
    with api.SessionLocal() as db:
        db.get(api.models.Port, vm["id"]).logical_port_name = None
        db.commit()
    headers = internal(api, monkeypatch)

    got = ok(api.client.post("/internal/metadata/networks", json={"ports": ["old-style-port"]}, headers=headers))

    assert [i["network_id"] for i in got["items"]] == [net["id"]]


def test_a_network_without_a_metadata_port_is_left_out(networking, monkeypatch):
    monkeypatch.delenv("METADATA_MODE", raising=False)
    api = installed(networking, monkeypatch, mode=None)
    net = network(api, ONE)
    vm = vm_port(api, ONE, net, "a1", "vm-a")
    headers = internal(api, monkeypatch)

    got = ok(api.client.post("/internal/metadata/networks", json={"ports": [vm["logical_port_name"]]}, headers=headers))

    assert got["items"] == []


def test_the_lookups_need_the_internal_token(api, monkeypatch):
    net = network(api, ONE)
    internal(api, monkeypatch)

    r1 = api.client.get("/internal/ports/by-address", params={"network": net["id"], "ip": "10.1.0.5"})
    r2 = api.client.post("/internal/metadata/networks", json={"ports": []})

    assert r1.status_code in (401, 403) and r2.status_code in (401, 403)


def test_a_network_with_two_subnets_lists_both_metadata_ports(api, monkeypatch):
    net = network(api, ONE)
    as_(api, ONE)
    ok(api.client.post("/subnets", json={"name": "web-s2", "network": net["id"], "cidr": "10.2.0.0/22", "gateway": "10.2.0.1"}))
    vm = vm_port(api, ONE, net, "a1", "vm-a")
    headers = internal(api, monkeypatch)

    got = ok(api.client.post("/internal/metadata/networks", json={"ports": [vm["logical_port_name"]]}, headers=headers))

    assert {i["network_id"] for i in got["items"]} == {net["id"]}
    assert sorted((i["ip"].rsplit(".", 2)[0], i["prefixlen"]) for i in got["items"]) == [("10.1", 24), ("10.2", 22)]
