"""Routed provider networks: a subnet bound to a segment, and the nodes that reach it."""
import pytest
import requests
from fastapi.testclient import TestClient

ADMIN = {"project_id": "proj-1", "role": "admin"}
MEMBER = {"project_id": "proj-1", "role": "member"}


@pytest.fixture(autouse=True)
def _router_metadata_mode(monkeypatch):
    # These tests count addresses and logical ports. In the default localport mode every IPv4 subnet with DHCP also gets
    # a metadata port (its first free address, one more logical port); that is tested in test_metadata_port.py.
    monkeypatch.setenv("METADATA_MODE", "router")


@pytest.fixture
def api(networking, monkeypatch):
    from shared.auth_middleware import require_auth, require_user_or_internal

    who = dict(ADMIN)
    networking.app.dependency_overrides[require_auth] = lambda: who
    networking.app.dependency_overrides[require_user_or_internal] = lambda: who
    calls = []

    def ovn(*args, **kwargs):
        calls.append(list(args))
        return f"uuid-{len(calls)}" if "create" in args else ""

    def no_auth_api(url, **kwargs):   # the quota check asks it; resolving its name is slow
        raise requests.ConnectionError("auth-api is not part of this test")

    monkeypatch.setattr(requests, "get", no_auth_api)
    monkeypatch.setattr(networking.ovn_cli, "ovn", ovn)
    monkeypatch.setattr(networking.events, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    networking.who, networking.calls = who, calls
    networking.client = TestClient(networking.app, raise_server_exceptions=False)
    assert networking.client.post("/networks", json={"name": "net-1"}).status_code == 201
    return networking


def seg(api, physnet="rack1", vlan=101, network="net-1", **body):
    body = {"network": network, "network_type": "vlan", "physical_network": physnet, "segmentation_id": vlan, **body}
    r = api.client.post("/segments", json=body)
    assert r.status_code == 201, r.text
    return r.json()["id"]


def subnet(api, name="s1", cidr="10.1.0.0/24", network="net-1", **body):
    body = {"name": name, "network": network, "cidr": cidr, "gateway": cidr.replace(".0/", ".1/").split("/")[0], **body}
    return api.client.post("/subnets", json=body)


def test_a_subnet_is_bound_to_a_segment_and_only_an_admin_sees_which(api):
    one, two = seg(api), seg(api, "rack2", 102)

    r = subnet(api, segment_id=one)
    assert r.status_code == 201 and r.json()["segment_id"] == one, r.text
    assert subnet(api, "s2", "10.2.0.0/24", segment_id=two).status_code == 201
    assert api.client.get("/subnets/s1").json()["segment_id"] == one

    api.who.update(MEMBER)
    assert api.client.get("/subnets/s1").json()["segment_id"] is None


def refused(r, status):
    assert r.status_code == status, (r.status_code, r.text)


def test_only_an_admin_binds(api):
    one = seg(api)
    api.who.update(MEMBER)
    refused(subnet(api, segment_id=one), 403)


def test_the_segment_must_exist_on_this_network_and_carry_a_localnet_port(api):
    assert api.client.post("/networks", json={"name": "net-2"}).status_code == 201
    other = seg(api, "rack9", 9, network="net-2")
    overlay = seg(api, None, None, network_type="geneve")

    refused(subnet(api, segment_id="nope"), 404)
    refused(subnet(api, segment_id=other), 404)
    refused(subnet(api, segment_id=overlay), 400)


def test_external_networks_and_ipv6_are_not_bound(api):
    assert api.client.post("/networks", json={"name": "ext", "external": True}).status_code == 201
    refused(subnet(api, network="ext", segment_id=seg(api, "rack3", 3, network="ext")), 400)

    one = seg(api)
    v6 = {"name": "six", "network": "net-1", "cidr": "fd00:1::/64", "ip_version": 6}
    refused(api.client.post("/subnets", json={**v6, "segment_id": one}), 400)
    assert subnet(api, segment_id=one).status_code == 201
    refused(api.client.post("/subnets", json=v6), 400)


def test_a_networks_subnets_are_all_bound_or_all_unbound(api):
    one = seg(api)
    assert subnet(api, segment_id=one).status_code == 201
    refused(subnet(api, "plain", "10.9.0.0/24"), 409)

    assert api.client.post("/networks", json={"name": "net-2"}).status_code == 201
    two = seg(api, "rack2", 2, network="net-2")
    assert subnet(api, "p", "10.8.0.0/24", network="net-2").status_code == 201
    refused(subnet(api, "b", "10.7.0.0/24", network="net-2", segment_id=two), 409)


def test_one_subnet_per_segment(api):
    one = seg(api)
    assert subnet(api, segment_id=one).status_code == 201
    refused(subnet(api, "s2", "10.2.0.0/24", segment_id=one), 409)


def test_segments_of_a_routed_network_use_different_physical_networks(api):
    one = seg(api)
    seg(api, "rack1", 200)
    refused(subnet(api, segment_id=one), 409)

    assert api.client.post("/networks", json={"name": "net-2"}).status_code == 201
    two = seg(api, "rack2", 2, network="net-2")
    assert subnet(api, "b", "10.7.0.0/24", network="net-2", segment_id=two).status_code == 201
    r = api.client.post("/segments", json={"network": "net-2", "network_type": "vlan", "physical_network": "rack2", "segmentation_id": 3})
    refused(r, 409)


def test_a_segment_with_a_subnet_is_not_deleted_and_goes_after_the_subnet(api):
    one = seg(api)
    assert subnet(api, segment_id=one).status_code == 201

    refused(api.client.delete(f"/segments/{one}"), 409)
    assert api.client.delete("/subnets/s1").status_code == 200
    assert api.client.delete(f"/segments/{one}").status_code == 200
    assert api.client.delete("/networks/net-1").status_code == 200


def test_a_router_takes_no_interface_on_a_bound_subnet(api):
    assert subnet(api, segment_id=seg(api)).status_code == 201
    assert api.client.post("/routers", json={"name": "r1"}).status_code == 201

    refused(api.client.post("/routers/r1/interfaces", json={"subnet": "s1"}), 409)


# ── which nodes reach a segment ──────────────────────────────────────────────

def chassis(hostname, mappings):
    return {"name": hostname, "hostname": hostname, "config": {"ovn-bridge-mappings": mappings}}


@pytest.fixture
def routed(api, monkeypatch):
    """net-1 with 10.1.0.0/24 on rack1 and 10.2.0.0/24 on rack2; comp03 maps both and so serves neither."""
    table = [chassis("comp01.lab", "rack1:br1"), chassis("comp02", "rack2:br2"), chassis("comp03", "rack1:br1,rack2:br2")]
    monkeypatch.setattr(api.ovn_cli, "_chassis_table", lambda: list(table))
    api.table = table
    with api.SessionLocal() as db:
        db.add(api.SecurityGroup(name="default", project_id=None))
        db.commit()
    api.one, api.two = seg(api), seg(api, "rack2", 102)
    for name, cidr, segment in (("r1", "10.1.0.0/24", api.one), ("r2", "10.2.0.0/24", api.two)):
        r = subnet(api, name, cidr, segment_id=segment)
        assert r.status_code == 201, r.text
    api.ids = {n: api.client.get(f"/subnets/{n}").json()["id"] for n in ("r1", "r2")}
    return api


def port(api, name="p1", network="net-1", **body):
    return api.client.post("/ports", json={"name": name, "network": network, **body})


@pytest.mark.parametrize("host,prefix", [("comp01", "10.1.0."), ("comp01.lab", "10.1.0."), ("comp02", "10.2.0.")])
def test_a_port_gets_an_address_of_the_segment_its_host_reaches(routed, host, prefix):
    r = port(routed, host=host)

    assert r.status_code == 201, r.text
    assert r.json()["fixed_ip"].startswith(prefix), r.json()


def test_without_a_host_the_subnet_must_be_named(routed):
    refused(port(routed), 400)

    r = port(routed, fixed_ips=[{"subnet_id": routed.ids["r2"]}])
    assert r.status_code == 201 and r.json()["fixed_ip"].startswith("10.2.0."), r.text


@pytest.mark.parametrize("body", [{"host": "comp03"}, {"host": "unknown"}])
def test_a_host_that_reaches_no_single_segment_gets_no_port(routed, body):
    refused(port(routed, **body), 409)


def test_a_named_subnet_must_agree_with_the_host(routed):
    refused(port(routed, host="comp01", fixed_ips=[{"subnet_id": routed.ids["r2"]}]), 409)


@pytest.mark.parametrize("host", ["comp01", "no-such-node"])
def test_only_an_administrator_names_the_host_of_a_port_by_hand(routed, host):
    """Else a user could ask node by node which segment each one reaches."""
    assert routed.client.post("/networks", json={"name": "plain"}).status_code == 201
    routed.who.update(MEMBER)

    refused(port(routed, host=host), 403)                      # the same answer whether or not the node reaches a segment
    refused(port(routed, "p2", "plain", host=host), 403)       # and whether or not the network is routed
    refused(port(routed, "p3", host=host, fixed_ips=[{"subnet_id": routed.ids["r1"]}]), 403)
    assert port(routed, "p4", fixed_ips=[{"subnet_id": routed.ids["r1"]}]).status_code == 201


@pytest.mark.parametrize("token,status", [("s3cret", 201), ("wrong", 401)])
def test_compute_api_names_the_host_on_behalf_of_a_member(routed, monkeypatch, token, status):
    """compute-api creates a server's ports as the user (X-Caller-Claims) with the node it picked."""
    from shared.auth_middleware import require_auth, require_user_or_internal
    from shared.internal import on_behalf_headers

    monkeypatch.setenv("INTERNAL_TOKEN", token)
    headers = on_behalf_headers({"sub": "u1", **MEMBER})       # what compute-api sends
    monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")              # what networking-api holds
    routed.app.dependency_overrides.pop(require_user_or_internal)
    routed.app.dependency_overrides.pop(require_auth)

    r = routed.client.post("/ports", json={"name": "srv-port", "network": "net-1", "host": "comp02"}, headers=headers)

    assert r.status_code == status, r.text
    if status == 201:
        assert r.json()["fixed_ips"][0]["ip_address"].startswith("10.2.0.")


def test_a_user_who_sends_a_wrong_internal_token_is_still_a_user(routed, monkeypatch):
    monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")
    routed.who.update(MEMBER)

    r = routed.client.post("/ports", json={"name": "p1", "network": "net-1", "host": "comp01"}, headers={"X-Internal-Token": "guess"})

    refused(r, 403)


def test_an_unreadable_southbound_database_is_503_not_a_guess(routed):
    routed.table.clear()

    refused(port(routed, host="comp01"), 503)
    refused(routed.client.get("/internal/segment-hosts", params={"network": network_id(routed)}), 503)


def test_a_plain_network_needs_neither_a_host_nor_the_southbound_database(routed):
    routed.table.clear()
    assert routed.client.post("/networks", json={"name": "plain"}).status_code == 201
    assert subnet(routed, "p", "10.9.0.0/24", network="plain").status_code == 201

    assert port(routed, "a", "plain").status_code == 201
    assert port(routed, "b", "plain", host="comp01").status_code == 201
    assert hosts(routed, network=network_id(routed, "plain")) is None


def network_id(api, name="net-1"):
    return api.client.get(f"/networks/{name}").json()["id"]


def hosts(api, **params):
    r = api.client.get("/internal/segment-hosts", params=params)
    assert r.status_code == 200, r.text
    return r.json()["hosts"]


def test_the_hosts_of_a_routed_network_are_those_with_a_segment_that_has_a_free_address(routed):
    assert hosts(routed, network=network_id(routed)) == ["comp01", "comp02"]

    assert routed.client.post("/networks", json={"name": "tiny"}).status_code == 201
    three = seg(routed, "rack1", 103, network="tiny")
    assert subnet(routed, "t", "10.3.0.0/30", network="tiny", segment_id=three).status_code == 201
    assert hosts(routed, network=network_id(routed, "tiny")) == ["comp01", "comp03"]   # comp03 maps one of tiny's segments

    assert port(routed, "full", "tiny", host="comp01").status_code == 201
    assert hosts(routed, network=network_id(routed, "tiny")) == []


def test_the_hosts_of_a_port_are_those_of_its_segment_and_restrictions_intersect(routed):
    first, second = port(routed, "a", host="comp01").json(), port(routed, "b", host="comp02").json()
    assert routed.client.post("/networks", json={"name": "plain"}).status_code == 201
    routed.table.append(chassis("comp04", "rack1:br1"))

    assert hosts(routed, port=first["id"]) == ["comp01", "comp04"]
    assert hosts(routed, port=[first["id"], second["id"]]) == []
    assert hosts(routed, network=[network_id(routed), network_id(routed, "plain")]) == ["comp01", "comp02", "comp04"]
    assert hosts(routed, network=network_id(routed), port=second["id"]) == ["comp02"]
    assert hosts(routed, network="nope", port="nope") is None


def test_the_hosts_that_reach_a_subnet_are_asked_by_subnet(routed):
    """Services that place a port on a node (containers, ALBs) ask which nodes reach the subnet the user named."""
    r = routed.client.get("/internal/segment-hosts", params=[("subnet", routed.ids["r2"])])

    assert r.status_code == 200 and r.json()["hosts"] == ["comp02"]
    assert routed.client.post("/networks", json={"name": "plain"}).status_code == 201
    plain = routed.client.post("/subnets", json={"name": "p", "network": "plain", "cidr": "10.7.0.0/24", "gateway": "10.7.0.1"}).json()
    assert routed.client.get("/internal/segment-hosts", params=[("subnet", plain["id"])]).json()["hosts"] is None
