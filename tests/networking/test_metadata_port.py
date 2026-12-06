"""With metadata_mode = localport every IPv4 subnet with DHCP gets a metadata port (an OVN localport) with an address of
that subnet, and a DHCP route to 169.254.169.254 through it; in router mode nothing of that exists."""
import sys

import pytest

from tests.networking.test_ovn_object_names import ADMIN, ONE, as_, network, ok, ovn_api, port, router


def installed(networking, monkeypatch, mode="localport"):
    if mode:
        monkeypatch.setenv("METADATA_MODE", mode)
    api = ovn_api(networking, monkeypatch)
    api.calls = []
    fake = api.ovn

    def record(*args, **kwargs):
        api.calls.append(args)
        return fake(*args, **kwargs)

    monkeypatch.setattr(api.ovn_cli, "ovn", record)
    return api


@pytest.fixture
def api(networking, monkeypatch):
    return installed(networking, monkeypatch)


def meta_port(api, net):
    with api.SessionLocal() as db:
        found = db.query(api.models.Port).filter_by(network_id=net["id"], device_owner="network:distributed").all()
        return found[0] if len(found) == 1 else (found or None)


def route_sets(api):
    return [c for c in api.calls if c[:2] == ("set", "DHCP_Options")]


def test_a_dhcp_subnet_gets_a_metadata_port_and_route(api):
    net = network(api, ONE)
    meta = meta_port(api, net)

    assert meta.name == meta.logical_port_name == f"meta-{net['subnets'][0]}"
    assert meta.subnet_id == net["subnets"][0]
    assert meta.device_id == f"ovnmeta-{net['id']}" and meta.project_id == "proj-1"
    assert meta.port_security_enabled is False and not meta.security_group_ids
    assert meta.logical_port_name in api.ovn.switches[net["ovn_name"]]
    assert ("lsp-set-type", meta.logical_port_name, "localport") in api.calls
    assert ("lsp-set-addresses", meta.logical_port_name, f"{meta.mac_address} {meta.ip_address}") in api.calls
    assert route_sets(api)[-1] == ("set", "DHCP_Options", "uuid-1",
                                  f'options:classless_static_route="{{169.254.169.254/32,{meta.ip_address}, 0.0.0.0/0,10.1.0.1}}"')


def test_localport_is_the_default(networking, monkeypatch):
    # opt-in in 1.0.24, the default since: an unset or empty metadata_mode gives every network its metadata port
    for unset in (None, ""):
        if unset is None:
            monkeypatch.delenv("METADATA_MODE", raising=False)
        else:
            monkeypatch.setenv("METADATA_MODE", unset)
        assert sys.modules["services.networking.app.config"].metadata_mode() == "localport", repr(unset)

    monkeypatch.delenv("METADATA_MODE", raising=False)
    api = installed(networking, monkeypatch, mode=None)
    net = network(api, ONE)

    assert meta_port(api, net) is not None and route_sets(api)


def test_router_mode_makes_no_metadata_port(networking, monkeypatch):
    api = installed(networking, monkeypatch, mode="router")
    net = network(api, ONE)

    assert meta_port(api, net) is None and not route_sets(api)


def test_a_vm_port_does_not_take_the_metadata_address(api):
    net = network(api, ONE)
    vm = port(api, ONE, net)

    assert vm["ip_address"] != meta_port(api, net).ip_address


def test_deleting_the_subnet_removes_the_metadata_port(api):
    net = network(api, ONE)
    lsp = meta_port(api, net).logical_port_name

    as_(api, ONE)
    ok(api.client.delete(f"/subnets/{net['subnets'][0]}"))
    ok(api.client.delete(f"/networks/{net['id']}"))

    assert meta_port(api, net) is None
    assert ("--if-exists", "lsp-del", lsp) in api.calls


def test_a_subnet_with_other_ports_still_cannot_be_deleted(api):
    net = network(api, ONE)
    port(api, ONE, net)

    as_(api, ONE)
    r = api.client.delete(f"/subnets/{net['subnets'][0]}")

    assert r.status_code == 409 and meta_port(api, net) is not None


def test_a_user_cannot_delete_the_metadata_port(api):
    net = network(api, ONE)

    as_(api, ONE)
    r = api.client.delete(f"/ports/{meta_port(api, net).id}")

    assert r.status_code == 409 and meta_port(api, net) is not None


def test_the_metadata_port_is_not_counted_against_the_port_quota(api, monkeypatch):
    net = network(api, ONE)
    quota = sys.modules["services.networking.app.quota"]

    class Answer:
        def raise_for_status(self):
            pass

        def json(self):
            return {"max_ports": 1}

    monkeypatch.setattr(quota.requests, "get", lambda *a, **k: Answer())
    as_(api, ONE)
    ok(api.client.post("/ports", json={"name": "only", "network": net["id"]}))
    r = api.client.post("/ports", json={"name": "two", "network": net["id"]})

    assert r.status_code == 413


def test_no_metadata_port_on_external_or_dhcp_less_networks(api):
    as_(api, ADMIN)
    ext = ok(api.client.post("/networks", json={"name": "public", "external": True}))
    ok(api.client.post("/subnets", json={"name": "public-s", "network": ext["id"], "cidr": "203.0.113.0/24",
                                         "gateway": "203.0.113.1"}))
    as_(api, ONE)
    plain = ok(api.client.post("/networks", json={"name": "plain"}))
    ok(api.client.post("/subnets", json={"name": "plain-s", "network": plain["id"], "cidr": "10.9.0.0/24",
                                         "gateway": "10.9.0.1", "enable_dhcp": False}))

    assert meta_port(api, ext) is None and meta_port(api, plain) is None


def by_subnet(api, net):
    ports = meta_port(api, net)
    ports = ports if isinstance(ports, list) else [ports] if ports else []
    return {p.subnet_id: p for p in ports}


def second_subnet(api, net):
    as_(api, ONE)
    return ok(api.client.post("/subnets", json={"name": "web-s2", "network": net["id"], "cidr": "10.2.0.0/24", "gateway": "10.2.0.1"}))


def test_a_second_ipv4_subnet_gets_its_own_port_and_route(api):
    net = network(api, ONE)
    second = second_subnet(api, net)
    ports = by_subnet(api, net)

    assert set(ports) == {net["subnets"][0], second["id"]}
    mine = ports[second["id"]]
    assert mine.name == f"meta-{second['id']}" and mine.ip_address.startswith("10.2.0.")
    assert mine.device_id == f"ovnmeta-{net['id']}"
    assert route_sets(api)[-1][-1] == f'options:classless_static_route="{{169.254.169.254/32,{mine.ip_address}, 0.0.0.0/0,10.2.0.1}}"'


def test_deleting_one_subnet_keeps_the_other_subnets_port(api):
    net = network(api, ONE)
    second = second_subnet(api, net)
    first_port = by_subnet(api, net)[net["subnets"][0]].id

    ok(api.client.delete(f"/subnets/{second['id']}"))

    assert {p.id for p in by_subnet(api, net).values()} == {first_port}
    assert ("--if-exists", "lsp-del", f"meta-{second['id']}") in api.calls


def test_a_routed_network_gets_a_port_on_every_bound_subnet(api):
    as_(api, ADMIN)
    net = ok(api.client.post("/networks", json={"name": "routed"}))
    bound = []
    for i, physnet in enumerate(("rack1", "rack2"), start=1):
        segment = ok(api.client.post("/segments", json={"network": net["id"], "network_type": "vlan", "physical_network": physnet,
                                                        "segmentation_id": 100 + i}))
        bound.append(ok(api.client.post("/subnets", json={"name": f"r{i}", "network": net["id"], "cidr": f"10.{i}.0.0/24",
                                                          "gateway": f"10.{i}.0.1", "segment_id": segment["id"]})))

    ports = by_subnet(api, net)

    assert set(ports) == {s["id"] for s in bound}
    assert all(p.ip_address.startswith(f"10.{i}.0.") for i, p in enumerate((ports[bound[0]["id"]], ports[bound[1]["id"]]), start=1))


def test_start_adds_ports_next_to_a_port_of_the_first_step(api):
    net = network(api, ONE)
    with api.SessionLocal() as db:   # as step 1 named it: after the network
        old = db.get(api.models.Port, meta_port(api, net).id)
        old.name = old.logical_port_name = f"meta-{net['id']}"
        db.commit()
    as_(api, ONE)
    with api.SessionLocal() as db:   # a second subnet made while metadata ports were off
        db.add(api.models.Subnet(name="web-s2", network_id=net["id"], cidr="10.2.0.0/24", gateway="10.2.0.1",
                                 gateway_ip="10.2.0.1", enable_dhcp=True, ip_version=4, dhcp_options_id="uuid-9",
                                 ovn_dhcp_options_uuid="uuid-9", project_id="proj-1"))
        db.commit()

    api.bootstrap.bootstrap_metadata_ports()

    ports = by_subnet(api, net)
    assert len(ports) == 2 and ports[net["subnets"][0]].name == f"meta-{net['id']}"


def test_no_metadata_route_on_routers_in_localport_mode(api, monkeypatch):
    l3 = sys.modules["services.networking.app.routers.l3"]
    monkeypatch.setattr(l3, "PROVIDER_HOST_IP_RAW", "192.0.2.5")
    net, rtr = network(api, ONE), router(api, ONE)

    ok(api.client.post(f"/routers/{rtr['id']}/interfaces", json={"subnet": net["subnets"][0]}))

    assert not any(r[1] == "169.254.169.254/32" for r in api.ovn.routes)


def test_router_mode_keeps_the_metadata_route_on_routers(networking, monkeypatch):
    api = installed(networking, monkeypatch, mode="router")
    l3 = sys.modules["services.networking.app.routers.l3"]
    monkeypatch.setattr(l3, "PROVIDER_HOST_IP_RAW", "192.0.2.5")
    net, rtr = network(api, ONE), router(api, ONE)

    ok(api.client.post(f"/routers/{rtr['id']}/interfaces", json={"subnet": net["subnets"][0]}))

    assert (rtr["ovn_name"], "169.254.169.254/32") in api.ovn.routes


def test_start_gives_existing_networks_a_metadata_port(networking, monkeypatch):
    api = installed(networking, monkeypatch, mode="router")
    net = network(api, ONE)
    assert meta_port(api, net) is None

    monkeypatch.setenv("METADATA_MODE", "localport")
    api.bootstrap.bootstrap_metadata_ports()

    meta = meta_port(api, net)
    assert meta is not None and meta.logical_port_name in api.ovn.switches[net["ovn_name"]]
    assert route_sets(api)


def test_start_twice_makes_one_port(api):
    net = network(api, ONE)

    api.bootstrap.bootstrap_metadata_ports()
    api.bootstrap.bootstrap_metadata_ports()

    assert not isinstance(meta_port(api, net), list)


def test_start_in_router_mode_removes_the_routes_and_keeps_the_ports(api, monkeypatch):
    net = network(api, ONE)

    monkeypatch.setenv("METADATA_MODE", "router")
    api.bootstrap.bootstrap_metadata_ports()

    assert ("remove", "DHCP_Options", "uuid-1", "options", "classless_static_route") in api.calls
    assert meta_port(api, net) is not None
    as_(api, ONE)
    ok(api.client.delete(f"/subnets/{net['subnets'][0]}"))
    assert meta_port(api, net) is None


def test_one_broken_network_does_not_stop_the_others(api, monkeypatch):
    first, second = network(api, ONE, "a", "10.1.0.0/24"), network(api, ONE, "b", "10.2.0.0/24")
    with api.SessionLocal() as db:
        for net in (first, second):
            db.delete(db.get(api.models.Port, meta_port(api, net).id))
        db.commit()
    real = api.metadata_port.ensure_metadata_ports

    def fail_first(db, network):
        if network.id == first["id"]:
            raise RuntimeError("ovn down")
        return real(db, network)

    monkeypatch.setattr(api.metadata_port, "ensure_metadata_ports", fail_first)
    api.bootstrap.bootstrap_metadata_ports()

    assert meta_port(api, first) is None and meta_port(api, second) is not None
