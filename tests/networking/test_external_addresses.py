"""Addresses on an external network: allocations are serialized per network, an address asked for by hand must be free,
and SNAT rows no router interface accounts for (left by releases that did not remove them) go at startup."""
import sys

import pytest

from tests.networking.test_ovn_object_names import ADMIN, ONE, as_, network, ok, ovn_api, router

POOL = ("203.0.113.10", "203.0.113.20")


@pytest.fixture
def api(networking, monkeypatch):
    api = ovn_api(networking, monkeypatch)
    api.locks = []
    real = api.ipam.lock_external_network
    monkeypatch.setattr(api.ipam, "lock_external_network", lambda db, net: (api.locks.append(net.id), real(db, net)))
    return api


def external(api):
    as_(api, ADMIN)
    ext = ok(api.client.post("/networks", json={"name": "public", "external": True}))
    ok(api.client.post("/subnets", json={"name": "public-s", "network": ext["id"], "cidr": "203.0.113.0/24",
                                         "gateway": "203.0.113.1", "allocation_start": POOL[0], "allocation_end": POOL[1]}))
    return api.client.get(f"/networks/{ext['id']}").json()


def routed_router(api, ext):
    net, rtr = network(api, ONE), router(api, ONE)
    ok(api.client.post(f"/routers/{rtr['id']}/interfaces", json={"subnet": net["subnets"][0]}))
    ok(api.client.post(f"/routers/{rtr['id']}/gateway", json={"external_network": ext["id"]}))
    return net, api.client.get(f"/routers/{rtr['id']}").json()


def test_every_allocation_on_an_external_network_takes_its_lock(api):
    ext = external(api)
    ok(api.client.post("/floating-ips", json={"external_network": ext["id"]}))
    routed_router(api, ext)
    vpn = sys.modules["services.networking.app.routers.vpn"]
    with api.SessionLocal() as db:
        vpn._allocate_outer_ip(db, db.get(api.models.Network, ext["id"]))

    assert api.locks == [ext["id"]] * 3


def test_a_floating_ip_asked_for_must_not_be_held_already(api):
    ext = external(api)
    _, rtr = routed_router(api, ext)
    gateway = rtr["external_gateway_info"]["external_fixed_ips"][0]["ip_address"]
    as_(api, ADMIN)
    taken = ok(api.client.post("/floating-ips", json={"external_network": ext["id"]}))["floating_ip_address"]

    for address in (gateway, taken):
        r = api.client.post("/floating-ips", json={"external_network": ext["id"], "floating_ip": address})
        assert r.status_code == 409, r.text
    assert api.client.post("/floating-ips", json={"external_network": ext["id"], "floating_ip": "198.51.100.7"}).status_code == 400
    assert ok(api.client.post("/floating-ips", json={"external_network": ext["id"], "floating_ip": "203.0.113.19"}))["floating_ip_address"] == "203.0.113.19"


def test_snat_rows_no_interface_accounts_for_are_removed_at_startup(api, monkeypatch):
    ext = external(api)
    net, rtr = routed_router(api, ext)
    plain = router(api, ONE, "no-gateway")
    leftovers = {rtr["ovn_name"]: ["10.1.0.0/24", "10.99.0.0/24"], plain["ovn_name"]: ["10.98.0.0/24"]}
    monkeypatch.setattr(api.ovn_cli, "router_snat_logical_ips", lambda name: leftovers.get(name, []))
    deleted = []
    real = api.ovn_cli.ovn
    monkeypatch.setattr(api.ovn_cli, "ovn", lambda *a, **k: (deleted.append(a) if "lr-nat-del" in a else None, real(*a, **k))[1])

    api.bootstrap.bootstrap_orphan_snat()

    assert sorted(d[-1] for d in deleted) == ["10.98.0.0/24", "10.99.0.0/24"]
    assert {d[2] for d in deleted} == {rtr["ovn_name"], plain["ovn_name"]}


def test_the_snat_rows_of_a_router_are_read_from_its_nat_records(networking, monkeypatch):
    answers = {
        ("get", "logical_router", "r1", "nat"): "[aaaa-1, bbbb-2, cccc-3]",
        ("--bare", "--columns=type,logical_ip", "list", "nat", "aaaa-1", "bbbb-2", "cccc-3"):
            "snat\n10.1.0.0/24\n\ndnat_and_snat\n10.1.0.5\n\nsnat\n10.2.0.0/24\n",
    }
    monkeypatch.setattr(networking.ovn_cli, "ovn", lambda *a, **k: answers.get(a, ""))

    assert networking.ovn_cli.router_snat_logical_ips("r1") == ["10.1.0.0/24", "10.2.0.0/24"]
    assert networking.ovn_cli.router_snat_logical_ips("empty") == []
