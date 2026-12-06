"""What the metadata proxies ask networking-api: the metadata ports of the networks a node's guests are on, and the ports
that may have sent from an address (in one network for the agent, in any for router mode); compute then names the one
server that has one of them."""
import pytest

from tests.networking.test_metadata_port import installed, meta_port
from tests.networking.test_ovn_object_names import ADMIN, ONE, TWO, as_, network, ok, port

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


def by_address(api, headers, ip, network=None):
    params = {"ip": ip, **({"network": network["id"]} if network else {})}
    return api.client.get("/internal/ports/by-address", params=params, headers=headers)


def test_the_same_address_in_two_networks_names_two_ports(api, monkeypatch):
    mine, theirs = network(api, ONE, "a", "10.1.0.0/24"), network(api, TWO, "b", "10.1.0.0/24")
    a, b = vm_port(api, ONE, mine, "a1", "vm-a"), vm_port(api, TWO, theirs, "b1", "vm-b")
    assert a["ip_address"] == b["ip_address"]
    headers = internal(api, monkeypatch)

    assert ok(by_address(api, headers, a["ip_address"], mine)) == {"ports": [a["id"]]}
    assert ok(by_address(api, headers, b["ip_address"], theirs)) == {"ports": [b["id"]]}
    assert sorted(ok(by_address(api, headers, a["ip_address"]))["ports"]) == sorted([a["id"], b["id"]])   # router mode


def test_a_port_without_a_device_is_named_too(api, monkeypatch):
    net = network(api, ONE)
    added = port(api, ONE, net, "added")   # `server port add` makes it so: compute keeps which server has it
    headers = internal(api, monkeypatch)

    assert ok(by_address(api, headers, added["ip_address"], net)) == {"ports": [added["id"]]}


def pair_port(api, who, net, name, pair):
    as_(api, who)
    return ok(api.client.post("/ports", json={"name": name, "network": net["id"], "allowed_address_pairs": [{"ip_address": pair}]}))


def test_a_pair_covering_the_address_in_its_own_subnets_names_that_port(api, monkeypatch):
    mine, theirs = network(api, ONE, "a", "10.1.0.0/24"), network(api, TWO, "b", "10.1.0.0/24")
    vm = vm_port(api, ONE, mine, "a1", "vm-a")
    same_net = pair_port(api, ONE, mine, "vip", vm["ip_address"])
    other_net = pair_port(api, TWO, theirs, "wide", "10.1.0.0/24")
    headers = internal(api, monkeypatch)

    assert sorted(ok(by_address(api, headers, vm["ip_address"], mine))["ports"]) == sorted([vm["id"], same_net["id"]])
    assert sorted(ok(by_address(api, headers, vm["ip_address"]))["ports"]) == sorted([vm["id"], same_net["id"], other_net["id"]])


def test_a_pair_outside_its_networks_subnets_names_nothing(api, monkeypatch):
    mine, theirs = network(api, ONE, "a", "10.1.0.0/24"), network(api, TWO, "b", "10.9.0.0/24")
    vm = vm_port(api, ONE, mine, "a1", "vm-a")
    pair_port(api, TWO, theirs, "everything", "0.0.0.0/0")
    headers = internal(api, monkeypatch)

    assert ok(by_address(api, headers, vm["ip_address"])) == {"ports": [vm["id"]]}


def test_an_address_no_vm_holds_is_not_found(api, monkeypatch):
    net = network(api, ONE)
    headers = internal(api, monkeypatch)
    meta = meta_port(api, net)

    for ip in ("10.1.0.200", meta.ip_address):   # the metadata port itself is no VM either
        assert by_address(api, headers, ip, net).status_code == 404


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


def test_only_an_administrator_or_a_service_makes_a_network_owned_port(api):
    net = network(api, ONE)

    as_(api, ONE)
    r = api.client.post("/ports", json={"name": "fake", "network": net["id"], "device_owner": "network:distributed"})
    assert r.status_code == 403
    as_(api, ADMIN)
    ok(api.client.post("/ports", json={"name": "real", "network": net["id"], "device_owner": "network:router_interface"}))
