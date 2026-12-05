"""Every router takes a gateway address of its own from the external network's pool, as a floating IP does; routers
made before keep the address all routers shared (just below the pool) until their gateway is cleared and set again."""
import sys

import pytest

from tests.networking.test_ovn_object_names import ADMIN, ONE, TWO, as_, network, ok, ovn_api, router

@pytest.fixture
def api(networking, monkeypatch):
    return ovn_api(networking, monkeypatch)


POOL = ("203.0.113.10", "203.0.113.20")
SHARED = "203.0.113.9"   # what every router took before: the address just below the pool


def external(api):
    as_(api, ADMIN)
    ext = ok(api.client.post("/networks", json={"name": "public", "external": True}))
    ok(api.client.post("/subnets", json={"name": "public-s", "network": ext["id"], "cidr": "203.0.113.0/24",
                                         "gateway": "203.0.113.1", "allocation_start": POOL[0], "allocation_end": POOL[1]}))
    return api.client.get(f"/networks/{ext['id']}").json()


def gateway(api, who, rtr, ext):
    as_(api, who)
    ok(api.client.post(f"/routers/{rtr['id']}/gateway", json={"external_network": ext["id"]}))
    return gateway_ip(api, who, rtr)


def gateway_ip(api, who, rtr):
    as_(api, who)
    info = api.client.get(f"/routers/{rtr['id']}").json()["external_gateway_info"]
    return info["external_fixed_ips"][0]["ip_address"] if info and info["external_fixed_ips"] else None


def snat_ip(api, rtr):
    (ip,) = {n[2] for n in api.ovn.nat if n[0] == rtr["ovn_name"] and n[1] == "snat"}
    return ip


def routed_router(api, who, ext, name="r1", cidr="10.1.0.0/24"):
    net, rtr = network(api, who, name + "-net", cidr), router(api, who, name)
    ok(api.client.post(f"/routers/{rtr['id']}/interfaces", json={"subnet": net["subnets"][0]}))
    return rtr, gateway(api, who, rtr, ext)


def test_two_routers_on_one_external_network_get_an_address_each(api):
    ext = external(api)
    mine, mine_ip = routed_router(api, ONE, ext)
    theirs, theirs_ip = routed_router(api, TWO, ext)

    assert mine_ip != theirs_ip
    assert {mine_ip, theirs_ip} <= {f"203.0.113.{i}" for i in range(10, 21)}
    assert (snat_ip(api, mine), snat_ip(api, theirs)) == (mine_ip, theirs_ip)


def test_a_cleared_gateway_gives_its_address_back(api):
    ext = external(api)
    rtr, ip = routed_router(api, ONE, ext)
    ok(api.client.delete(f"/routers/{rtr['id']}/gateway"))

    as_(api, ADMIN)
    fip = ok(api.client.post("/floating-ips", json={"external_network": ext["id"]}))

    assert fip["floating_ip_address"] == ip


def test_floating_ips_and_router_gateways_never_share_an_address(api):
    ext = external(api)
    as_(api, ADMIN)
    fip = ok(api.client.post("/floating-ips", json={"external_network": ext["id"]}))
    _, ip = routed_router(api, ONE, ext)
    as_(api, ADMIN)
    later = ok(api.client.post("/floating-ips", json={"external_network": ext["id"]}))

    assert len({fip["floating_ip_address"], ip, later["floating_ip_address"]}) == 3


def test_vpn_and_bgp_outer_addresses_are_skipped_and_skip_routers(api):
    ext = external(api)
    rtr = router(api, ONE)
    with api.SessionLocal() as db:
        db.add_all([api.models.VPNGateway(router_id=rtr["id"], project_id="proj-1", host="h", transit_cidr="100.101.0.0/30",
                                          outer_network_id=ext["id"], outer_ip=POOL[0], inner_mac="m1", outer_mac="m2"),
                    api.models.BGPSpeaker(router_id=rtr["id"], project_id="proj-1", host="h", outer_network_id=ext["id"],
                                          outer_ip="203.0.113.11", outer_mac="m3")])
        db.commit()

    _, ip = routed_router(api, TWO, ext, "r2")
    assert ip == "203.0.113.12"

    vpn = sys.modules["services.networking.app.routers.vpn"]
    with api.SessionLocal() as db:
        assert vpn._allocate_outer_ip(db, db.get(api.models.Network, ext["id"])) == "203.0.113.13"


def test_a_router_made_before_keeps_the_shared_address_until_its_gateway_is_set_again(api):
    ext = external(api)
    net = network(api, ONE)
    with api.SessionLocal() as db:   # as an earlier release stored it: a gateway, no address of its own
        db.add(api.models.Router(id="r-old", name="old-r", project_id="proj-1", external_network_id=ext["id"]))
        db.commit()
    old = {"id": "r-old", "ovn_name": "old-r"}
    as_(api, ONE)
    ok(api.client.post("/routers/r-old/interfaces", json={"subnet": net["subnets"][0]}))

    assert gateway_ip(api, ONE, old) == SHARED and snat_ip(api, old) == SHARED
    _, new_ip = routed_router(api, TWO, ext, "r2", "10.2.0.0/24")
    assert new_ip == POOL[0]

    as_(api, ONE)
    ok(api.client.delete("/routers/r-old/gateway"))
    assert gateway(api, ONE, old, ext) == "203.0.113.11" == snat_ip(api, old)


def test_setting_the_same_gateway_again_keeps_the_address(api):
    ext = external(api)
    rtr, ip = routed_router(api, ONE, ext)

    assert gateway(api, ONE, rtr, ext) == ip


def test_qos_and_the_bgp_agent_use_the_routers_own_address(api):
    ext = external(api)
    routed_router(api, ONE, ext)                       # takes the first address
    rtr, ip = routed_router(api, TWO, ext, "r2", "10.2.0.0/24")
    with api.SessionLocal() as db:
        db.add(api.models.BGPSpeaker(router_id=rtr["id"], project_id="proj-2", host="h1", outer_network_id=ext["id"],
                                     outer_ip="203.0.113.19", outer_mac="m3"))
        db.commit()
        target = api.qos_ovn.router_target(db, db.get(api.models.Router, rtr["id"]))
        bgp = sys.modules["services.networking.app.routers.bgp_agent"].get_bgp_agent_config("h1", db)

    assert target.address == ip
    (speaker,) = bgp["speakers"]
    assert speaker["router_ext_ip"] == ip


def test_an_external_network_without_a_pool_keeps_the_upstream_address(api):
    as_(api, ADMIN)
    ext = ok(api.client.post("/networks", json={"name": "public", "external": True}))
    ext = api.client.get(f"/networks/{ext['id']}").json()
    net, rtr = network(api, ONE), router(api, ONE)
    ok(api.client.post(f"/routers/{rtr['id']}/interfaces", json={"subnet": net["subnets"][0]}))
    as_(api, ONE)
    ok(api.client.post(f"/routers/{rtr['id']}/gateway", json={"external_network": ext["id"]}))

    with api.SessionLocal() as db:
        upstream = db.get(api.models.Network, ext["id"]).gateway_ip
    assert snat_ip(api, rtr) == upstream
