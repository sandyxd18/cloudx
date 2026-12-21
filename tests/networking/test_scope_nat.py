"""A subnet in the same address scope as the router's gateway network goes out with its own addresses: no snat row. Only a pool
of the scope's own project counts, so a project that may use a shared scope cannot send any prefix it likes to the outside."""
import pytest

from tests.networking.test_ovn_object_names import ADMIN, ONE, as_, ok, ovn_api, port, router


@pytest.fixture
def api(networking, monkeypatch):
    return ovn_api(networking, monkeypatch)


def pool(api, name, prefix, scope_id=None, **extra):
    return ok(api.client.post("/subnetpools", json={"name": name, "prefixes": [prefix], "default_prefixlen": 24, "max_prefixlen": 28,
                                                    "address_scope_id": scope_id, **extra}))


@pytest.fixture
def cloud(api):
    """An admin's shared scope with an external network in it and a shared pool of tenant addresses."""
    as_(api, ADMIN)
    api.scope = ok(api.client.post("/address-scopes", json={"name": "routable", "shared": True}))["id"]
    api.outside = pool(api, "outside", "203.0.113.0/24", api.scope)["id"]
    api.tenants = pool(api, "tenants", "10.20.0.0/16", api.scope, shared=True)["id"]
    ext = ok(api.client.post("/networks", json={"name": "public", "external": True}))
    api.ext_subnet = ok(api.client.post("/subnets", json={
        "name": "public-s", "network": ext["id"], "subnetpool_id": api.outside, "cidr": "203.0.113.0/24", "gateway": "203.0.113.1",
        "allocation_start": "203.0.113.10", "allocation_end": "203.0.113.20"}))["id"]
    api.ext = ext["id"]
    return api


def tenant_subnet(api, name, who=ONE, **body):
    as_(api, who)
    net = ok(api.client.post("/networks", json={"name": name}))
    return ok(api.client.post("/subnets", json={"name": f"{name}-s", "network": net["id"], **body}))


def attach(api, rtr, subnet):
    ok(api.client.post(f"/routers/{rtr['id']}/interfaces", json={"subnet": subnet["id"]}))


def set_gateway(api, rtr):
    ok(api.client.post(f"/routers/{rtr['id']}/gateway", json={"external_network": api.ext}))


def snat(api, rtr):
    return {n[3] for n in api.ovn.nat if n[0] == rtr["ovn_name"] and n[1] == "snat"}


@pytest.mark.parametrize("gateway_first", [True, False])
def test_only_the_subnet_of_another_scope_gets_snat(cloud, gateway_first):
    routable = tenant_subnet(cloud, "a", subnetpool_id=cloud.tenants)
    private = tenant_subnet(cloud, "b", cidr="10.1.0.0/24", gateway="10.1.0.1")
    rtr = router(cloud, ONE)
    if gateway_first:
        set_gateway(cloud, rtr)
    attach(cloud, rtr, routable)
    attach(cloud, rtr, private)
    if not gateway_first:
        set_gateway(cloud, rtr)

    assert snat(cloud, rtr) == {"10.1.0.0/24"}


def test_a_floating_ip_still_works_in_the_same_scope(cloud):
    sub = tenant_subnet(cloud, "a", subnetpool_id=cloud.tenants)
    rtr = router(cloud, ONE)
    attach(cloud, rtr, sub)
    set_gateway(cloud, rtr)
    vm = port(cloud, ONE, {"id": sub["network_id"]}, "vm")
    fip = ok(cloud.client.post("/floating-ips", json={"external_network": cloud.ext}))
    ok(cloud.client.post(f"/floating-ips/{fip['id']}/associate", json={"port": vm["id"]}))

    assert {n[1] for n in cloud.ovn.nat} == {"dnat_and_snat"}


def test_another_projects_pool_in_the_shared_scope_keeps_its_snat(cloud):
    as_(cloud, ONE)
    mine = pool(cloud, "mine", "8.8.8.0/24", cloud.scope)["id"]   # it may join the scope, not choose what the outside sees
    rtr = router(cloud, ONE)
    attach(cloud, rtr, tenant_subnet(cloud, "a", subnetpool_id=mine))
    set_gateway(cloud, rtr)

    assert snat(cloud, rtr) == {"8.8.8.0/24"}


def test_a_gateway_network_without_a_scope_changes_nothing(cloud):
    as_(cloud, ADMIN)
    plain = ok(cloud.client.post("/networks", json={"name": "plain", "external": True}))
    ok(cloud.client.post("/subnets", json={"name": "plain-s", "network": plain["id"], "cidr": "198.51.100.0/24", "gateway": "198.51.100.1",
                                           "allocation_start": "198.51.100.10", "allocation_end": "198.51.100.20"}))
    cloud.ext = plain["id"]
    rtr = router(cloud, ONE)
    set_gateway(cloud, rtr)
    attach(cloud, rtr, tenant_subnet(cloud, "a", cidr="10.1.0.0/24", gateway="10.1.0.1"))       # no scope either:
    attach(cloud, rtr, tenant_subnet(cloud, "b", subnetpool_id=cloud.tenants))                  # none is not a scope

    assert snat(cloud, rtr) == {"10.1.0.0/24", "10.20.0.0/24"}


def test_the_rows_follow_the_scope_of_the_external_network(cloud):
    """Its scope is what its subnets' pools share, so making or deleting a subnet there can change it."""
    rtr = router(cloud, ONE)
    attach(cloud, rtr, tenant_subnet(cloud, "a", subnetpool_id=cloud.tenants))
    set_gateway(cloud, rtr)
    assert snat(cloud, rtr) == set()

    as_(cloud, ADMIN)
    extra = ok(cloud.client.post("/subnets", json={"name": "public-2", "network": cloud.ext, "cidr": "192.0.2.0/24", "gateway": "192.0.2.1"}))
    assert snat(cloud, rtr) == {"10.20.0.0/24"}

    ok(cloud.client.delete(f"/subnets/{extra['id']}"))
    assert snat(cloud, rtr) == set()


def test_start_removes_the_rows_an_older_version_made(cloud, monkeypatch):
    rtr = router(cloud, ONE)
    attach(cloud, rtr, tenant_subnet(cloud, "a", subnetpool_id=cloud.tenants))
    attach(cloud, rtr, tenant_subnet(cloud, "b", cidr="10.1.0.0/24", gateway="10.1.0.1"))
    set_gateway(cloud, rtr)
    cloud.ovn.nat.add((rtr["ovn_name"], "snat", "203.0.113.10", "10.20.0.0/24"))
    monkeypatch.setattr(cloud.ovn_cli, "router_snat_logical_ips", lambda name: sorted(n[3] for n in cloud.ovn.nat if n[0] == name))

    cloud.bootstrap.bootstrap_orphan_snat()

    assert snat(cloud, rtr) == {"10.1.0.0/24"}
