"""Routed provider networks: a subnet bound to a segment, and the nodes that reach it."""
import pytest
import requests
from fastapi.testclient import TestClient

ADMIN = {"project_id": "proj-1", "role": "admin"}
MEMBER = {"project_id": "proj-1", "role": "member"}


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
