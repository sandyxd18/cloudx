"""One address on an external network has one holder: ports, floating IPs, router gateways, VPN gateways and BGP speakers.
The network is visible to every project, so without this a member could take another project's floating IP with a port."""
import importlib

import pytest

from tests.networking.test_ovn_object_names import ADMIN, ONE, TWO, as_, ok, ovn_api


@pytest.fixture
def api(networking, monkeypatch):
    api = ovn_api(networking, monkeypatch)
    as_(api, ADMIN)
    api.ext = ok(api.client.post("/networks", json={"name": "ext", "external": True}))
    ok(api.client.post("/subnets", json={"name": "ext-s", "network": "ext", "cidr": "172.30.0.0/24", "gateway": "172.30.0.1",
                                         "allocation_start": "172.30.0.100", "allocation_end": "172.30.0.104"}))
    return api


def fip(api, who=ONE):
    as_(api, who)
    return ok(api.client.post("/floating-ips", json={"name": f"f-{who['project_id']}", "external_network": api.ext["id"]}))["floating_ip_address"]


def gateway(api, who=ONE):
    as_(api, who)
    r = ok(api.client.post("/routers", json={"name": f"r-{who['project_id']}"}))
    ok(api.client.post(f"/routers/{r['id']}/gateway", json={"external_network": api.ext["id"]}))
    return ok(api.client.get(f"/routers/{r['id']}"))["external_gateway_info"]["external_fixed_ips"][0]["ip_address"]


def port(api, name="p", who=TWO, **body):
    as_(api, who)
    return api.client.post("/ports", json={"name": name, "network": api.ext["id"], **body})


@pytest.mark.parametrize("holder", [fip, gateway])
def test_a_port_does_not_get_the_address_of_a_floating_ip_or_a_router(api, holder):
    taken = holder(api)

    assert port(api, fixed_ip=taken).status_code == 409
    assert ok(port(api))["fixed_ip"] != taken


@pytest.mark.parametrize("holder", [fip, gateway])
def test_a_floating_ip_or_a_router_does_not_get_the_address_of_a_port(api, holder):
    taken = ok(port(api))["fixed_ip"]

    assert holder(api) != taken


def test_vpn_and_bgp_addresses_avoid_ports_too(api, networking):
    vpn = importlib.import_module("services.networking.app.routers.vpn")
    with networking.SessionLocal() as db:
        network = db.get(networking.models.Network, api.ext["id"])
        network.provider_cidr, network.allocation_start = "172.30.0.0/24", "172.30.0.100"
        db.commit()
    taken = ok(port(api))["fixed_ip"]

    with networking.SessionLocal() as db:
        assert vpn._allocate_outer_ip(db, db.get(networking.models.Network, api.ext["id"])).split("/")[0] != taken


def test_every_address_of_the_pool_is_given_once(api):
    seen = [ok(port(api, "p1"))["fixed_ip"], fip(api), gateway(api), fip(api, TWO), ok(port(api, "p2"))["fixed_ip"]]

    assert sorted(seen) == [f"172.30.0.{n}" for n in range(100, 105)]
    assert port(api, "p3").status_code == 409
