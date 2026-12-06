"""A network's logical switch and a router's logical router are named by their id: the names users give are unique
within a project only, and OVN has one namespace for all."""
import pytest
import requests
from fastapi.testclient import TestClient

ONE = {"project_id": "proj-1", "role": "member"}
TWO = {"project_id": "proj-2", "role": "member"}
ADMIN = {"project_id": "admin", "role": "admin"}


class Ovn:
    """A stand-in for the northbound database: objects are kept by name, as OVN does."""

    def __init__(self):
        self.switches, self.routers = {}, {}   # name -> set of port names
        self.nat, self.routes = set(), set()   # (router, ...)

    def __call__(self, *args, **kwargs):
        words = [a for a in args if not a.startswith("--")]
        if "--" in args:                       # "lsp-add sw p -- set ..." : the first command is enough here
            words = [a for a in args[:args.index("--")] if not a.startswith("--")]
        command, rest = words[0], words[1:]
        if command == "ls-add":
            self.switches.setdefault(rest[0], set())
        elif command == "ls-del":
            self.switches.pop(rest[0], None)
        elif command == "lr-add":
            self.routers.setdefault(rest[0], set())
        elif command == "lr-del":
            self.routers.pop(rest[0], None)
            self.nat = {n for n in self.nat if n[0] != rest[0]}
            self.routes = {r for r in self.routes if r[0] != rest[0]}
        elif command == "lsp-add":
            self.switches.setdefault(rest[0], set()).add(rest[1])   # lsp-add creates nothing on a missing switch in OVN;
        elif command == "lsp-del":                                  # here it does, so that a wrong name shows
            for ports in self.switches.values():
                ports.discard(rest[0])
        elif command == "lrp-add":
            self.routers.setdefault(rest[0], set()).add(rest[1])
        elif command == "lrp-del":
            for ports in self.routers.values():
                ports.discard(rest[0])
        elif command == "lr-nat-add":
            self.nat.add((rest[0], rest[1], rest[2], rest[3]))   # router, type, external ip, logical ip
        elif command == "lr-nat-del":                             # as ovn-nbctl: an snat row is matched by its
            def hit(n):                                           # logical ip, the others by the external one
                if n[0] != rest[0] or (len(rest) > 1 and n[1] != rest[1]):
                    return False
                return len(rest) < 3 or rest[2] == (n[3] if n[1] == "snat" else n[2])
            self.nat = {n for n in self.nat if not hit(n)}
        elif command == "lr-route-add":
            self.routes.add((rest[0], rest[1]))
        elif command == "lr-route-del":
            self.routes = {r for r in self.routes if r[:len(rest[:2])] != tuple(rest[:2])}
        return "uuid-1" if "create" in args else ""


@pytest.fixture(autouse=True)
def _router_metadata_mode(monkeypatch):
    # These tests count addresses and logical ports. In the default localport mode every IPv4 subnet with DHCP also gets
    # a metadata port (its first free address, one more logical port); that is tested in test_metadata_port.py.
    monkeypatch.setenv("METADATA_MODE", "router")


@pytest.fixture
def api(networking, monkeypatch):
    return ovn_api(networking, monkeypatch)


def ovn_api(networking, monkeypatch):
    """networking-api on the OVN stand-in, as admin; other test modules build their fixture on it."""
    from shared.auth_middleware import require_auth, require_user_or_internal

    who = dict(ADMIN)
    networking.app.dependency_overrides[require_auth] = lambda: who
    networking.app.dependency_overrides[require_user_or_internal] = lambda: who
    ovn = Ovn()

    def no_auth_api(url, **kwargs):   # the quota check asks it; resolving its name is slow
        raise requests.ConnectionError("auth-api is not part of this test")

    monkeypatch.setattr(requests, "get", no_auth_api)
    monkeypatch.setattr(networking.ovn_cli, "ovn", ovn)
    monkeypatch.setattr(networking.events, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    with networking.SessionLocal() as db:
        db.add(networking.SecurityGroup(name="default", project_id=None))
        db.commit()
    networking.who, networking.ovn = who, ovn
    networking.client = TestClient(networking.app, raise_server_exceptions=False)
    return networking


def as_(api, who):
    api.who.clear()
    api.who.update(who)


def ok(r, status=(200, 201)):
    assert r.status_code in ((status,) if isinstance(status, int) else status), r.text
    return r.json()


def network(api, who, name="web", cidr="10.1.0.0/24"):
    as_(api, who)
    net = ok(api.client.post("/networks", json={"name": name}))
    ok(api.client.post("/subnets", json={"name": f"{name}-s", "network": net["id"], "cidr": cidr, "gateway": cidr.replace(".0/24", ".1")}))
    return api.client.get(f"/networks/{net['id']}").json()


def router(api, who, name="r1"):
    as_(api, who)
    made = ok(api.client.post("/routers", json={"name": name}))
    return api.client.get(f"/routers/{made['id']}").json()


def port(api, who, net, name="p1"):
    as_(api, who)
    return ok(api.client.post("/ports", json={"name": name, "network": net["id"]}))


def test_a_new_network_and_router_are_named_by_their_id_in_ovn(api):
    net, rtr = network(api, ONE), router(api, ONE)

    assert net["ovn_name"] == f"net-{net['id']}" and rtr["ovn_name"] == f"router-{rtr['id']}"
    assert set(api.ovn.switches) == {net["ovn_name"]} and set(api.ovn.routers) == {rtr["ovn_name"]}
    assert net["name"] == "web" and rtr["name"] == "r1"


def test_two_projects_with_the_same_network_name_get_a_switch_each(api):
    mine, theirs = network(api, ONE), network(api, TWO)
    mine_port, theirs_port = port(api, ONE, mine), port(api, TWO, theirs)

    assert mine["ovn_name"] != theirs["ovn_name"]
    assert api.ovn.switches[mine["ovn_name"]] >= {mine_port["logical_port_name"]}
    assert api.ovn.switches[theirs["ovn_name"]] >= {theirs_port["logical_port_name"]}

    as_(api, TWO)
    ok(api.client.delete(f"/ports/{theirs_port['id']}"))
    ok(api.client.delete(f"/subnets/{theirs['subnets'][0]}"))
    ok(api.client.delete(f"/networks/{theirs['id']}"))

    assert set(api.ovn.switches) == {mine["ovn_name"]}
    assert mine_port["logical_port_name"] in api.ovn.switches[mine["ovn_name"]]


def test_two_projects_with_the_same_router_name_get_a_router_each(api):
    mine, theirs = router(api, ONE), router(api, TWO)

    as_(api, TWO)
    ok(api.client.delete(f"/routers/{theirs['id']}"))

    assert set(api.ovn.routers) == {mine["ovn_name"]}


def test_a_router_interface_joins_the_router_and_the_switch_by_their_ids(api):
    net, rtr = network(api, ONE), router(api, ONE)
    subnet = net["subnets"][0]

    ok(api.client.post(f"/routers/{rtr['id']}/interfaces", json={"subnet": subnet}))

    (lrp,) = api.ovn.routers[rtr["ovn_name"]]
    (lsp,) = api.ovn.switches[net["ovn_name"]]
    assert lrp == f"lrp-{rtr['ovn_name']}-{subnet}" and lsp == f"lsp-{rtr['ovn_name']}-{subnet}"

    ok(api.client.delete(f"/routers/{rtr['id']}/interfaces/{subnet}"))
    assert api.ovn.routers[rtr["ovn_name"]] == set() and api.ovn.switches[net["ovn_name"]] == set()


def test_the_gateway_and_floating_ips_go_to_the_routers_own_logical_router(api):
    as_(api, ADMIN)
    ext = ok(api.client.post("/networks", json={"name": "public", "external": True}))
    ext = api.client.get(f"/networks/{ext['id']}").json()
    net, rtr = network(api, ONE), router(api, ONE)
    ok(api.client.post(f"/routers/{rtr['id']}/interfaces", json={"subnet": net["subnets"][0]}))
    ok(api.client.post(f"/routers/{rtr['id']}/gateway", json={"external_network": ext["id"]}))

    assert f"lrp-{rtr['ovn_name']}-external" in api.ovn.routers[rtr["ovn_name"]]
    assert f"lsp-{rtr['ovn_name']}-external" in api.ovn.switches[ext["ovn_name"]]
    assert {n[:2] for n in api.ovn.nat} == {(rtr["ovn_name"], "snat")}
    ok(api.client.put(f"/routers/{rtr['id']}", json={"routes": [{"destination": "192.168.9.0/24", "nexthop": "10.1.0.9"}]}))
    assert api.ovn.routes == {(rtr["ovn_name"], "192.168.9.0/24")}

    vm = port(api, ONE, net, "vm")
    fip = ok(api.client.post("/floating-ips", json={"external_network": ext["id"]}))
    ok(api.client.post(f"/floating-ips/{fip['id']}/associate", json={"port": vm["id"], "router": rtr["id"]}))
    assert {n[:2] for n in api.ovn.nat} == {(rtr["ovn_name"], "snat"), (rtr["ovn_name"], "dnat_and_snat")}

    ok(api.client.post(f"/floating-ips/{fip['id']}/disassociate"))
    ok(api.client.delete(f"/routers/{rtr['id']}/gateway"))
    assert api.ovn.nat == set()
    assert f"lsp-{rtr['ovn_name']}-external" not in api.ovn.switches[ext["ovn_name"]]


def test_a_segment_port_is_on_the_networks_own_switch(api):
    as_(api, ADMIN)
    net = ok(api.client.post("/networks", json={"name": "rack"}))
    net = api.client.get(f"/networks/{net['id']}").json()

    ok(api.client.post("/segments", json={"network": net["id"], "network_type": "vlan", "physical_network": "rack1", "segmentation_id": 101}))

    (seg_port,) = api.ovn.switches[net["ovn_name"]]
    assert seg_port.startswith(f"{net['ovn_name']}-seg-")


def test_rows_made_before_keep_the_ovn_objects_named_after_them(api):
    with api.SessionLocal() as db:   # as an earlier release stored them: no ovn_name
        db.add_all([api.models.Network(id="n-old", name="old-net", project_id="proj-1"),
                    api.models.Subnet(id="s-old", name="old-s", network_id="n-old", cidr="10.9.0.0/24", gateway="10.9.0.1", ip_version=4),
                    api.models.Router(id="r-old", name="old-r", project_id="proj-1")])
        db.commit()
    api.ovn.switches["old-net"], api.ovn.routers["old-r"] = set(), set()
    as_(api, ONE)

    assert api.client.get("/networks/n-old").json()["ovn_name"] == "old-net"
    assert api.client.get("/routers/r-old").json()["ovn_name"] == "old-r"
    made = port(api, ONE, {"id": "n-old"})
    ok(api.client.post("/routers/r-old/interfaces", json={"subnet": "s-old"}))

    assert made["logical_port_name"] in api.ovn.switches["old-net"] and made["logical_switch_name"] == "old-net"
    assert api.ovn.routers["old-r"] == {"lrp-old-r-s-old"}
    ok(api.client.delete("/routers/r-old"))
    assert "old-r" not in api.ovn.routers


def test_removing_an_interface_drops_the_snat_of_its_subnet(api):
    as_(api, ADMIN)
    ext = ok(api.client.post("/networks", json={"name": "public", "external": True}))
    one, two, rtr = network(api, ONE), network(api, ONE, "db", "10.2.0.0/24"), router(api, ONE)
    ok(api.client.post(f"/routers/{rtr['id']}/gateway", json={"external_network": ext["id"]}))
    for net in (one, two):
        ok(api.client.post(f"/routers/{rtr['id']}/interfaces", json={"subnet": net["subnets"][0]}))
    assert {n[3] for n in api.ovn.nat} == {"10.1.0.0/24", "10.2.0.0/24"}

    ok(api.client.delete(f"/routers/{rtr['id']}/interfaces/{two['subnets'][0]}"))

    assert {n[3] for n in api.ovn.nat} == {"10.1.0.0/24"}


def test_clearing_the_gateway_drops_the_snat_of_every_subnet(api):
    as_(api, ADMIN)
    ext = ok(api.client.post("/networks", json={"name": "public", "external": True}))
    one, two, rtr = network(api, ONE), network(api, ONE, "db", "10.2.0.0/24"), router(api, ONE)
    for net in (one, two):
        ok(api.client.post(f"/routers/{rtr['id']}/interfaces", json={"subnet": net["subnets"][0]}))
    ok(api.client.post(f"/routers/{rtr['id']}/gateway", json={"external_network": ext["id"]}))
    assert len(api.ovn.nat) == 2

    ok(api.client.delete(f"/routers/{rtr['id']}/gateway"))

    assert api.ovn.nat == set()
