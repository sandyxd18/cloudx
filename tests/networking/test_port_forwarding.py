"""Port forwarding: a port of a floating IP goes to a port of a server. OVN gets one load balancer for each floating IP and protocol, on the
router and on the switch of the server (its neighbours reach it at the same address)."""
import re

import pytest
from fastapi.testclient import TestClient

from tests.networking.test_floating_ip_ownership import interface, server_port


class Ovn:
    """The load balancers of a northbound database: name -> (protocol, {vip: backend}, holders)."""

    def __init__(self):
        self.lbs, self.announced = {}, {}

    def __call__(self, *args, **kwargs):
        if args[:2] == ("--if-exists", "get"):
            return '"02:aa:aa:aa:aa:aa"'
        steps, step = [], []
        for a in args:
            if a == "--":
                steps.append(step)
                step = []
            else:
                step.append(a)
        for words in [s for s in (*steps, step) if s]:
            plain = [w for w in words if not w.startswith("--")]
            if plain[0] == "lb-del":
                self.lbs.pop(plain[1], None)
            elif plain[:2] == ["create", "load_balancer"]:
                told = dict(w.split("=", 1) for w in plain[2:])
                self.last = told["name"]
                self.lbs[told["name"]] = (told["protocol"], dict(re.findall(r'"([^"]+)"="([^"]+)"', told["vips"])), set())
            elif plain[0] == "add" and plain[3] == "load_balancer":
                self.lbs[self.last][2].add(plain[2])
            elif plain[:2] == ["set", "logical_switch_port"] and "nat-addresses" in plain[3]:
                self.announced[plain[2]] = plain[3].split('"')[1].split()[1:]
            elif plain[0] == "remove" and plain[-1] == "nat-addresses":
                self.announced.pop(plain[2], None)
        return ""


@pytest.fixture
def api(networking, monkeypatch):
    from shared.auth_middleware import require_auth, require_user_or_internal

    who = {"project_id": "proj-a", "role": "member"}
    for dep in (require_auth, require_user_or_internal):
        networking.app.dependency_overrides[dep] = lambda: who
    networking.who, networking.nb = who, Ovn()
    monkeypatch.setattr(networking.ovn_cli, "ovn", networking.nb)
    monkeypatch.setattr(networking.events, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    networking.client = TestClient(networking.app)
    m = networking.models
    with networking.db.SessionLocal() as db:
        db.add(m.Network(id="ext", name="public", external=True, provider_cidr="203.0.113.0/24", gateway_ip="203.0.113.1"))
        for p, n in (("a", 1), ("b", 2)):
            db.add_all([m.Network(id=f"n-{p}", name="net", project_id=f"proj-{p}", _ovn_name=f"net-{p}"),
                        m.Subnet(id=f"s-{p}", name="sub", network_id=f"n-{p}", cidr=f"10.0.{n}.0/24", gateway=f"10.0.{n}.1"),
                        m.Router(id=f"r-{p}", name="rtr", _ovn_name=f"router-{p}", project_id=f"proj-{p}", external_network_id="ext"),
                        interface(m, f"r-{p}", f"s-{p}", f"10.0.{n}.1/24")])
        db.add_all([server_port(m, "a", "web", "10.0.1.5"), server_port(m, "a", "db", "10.0.1.6"), server_port(m, "b", "web", "10.0.2.5")])
        db.add_all([m.FloatingIP(id=f"f-{i}", name=f"fip-{i}", floating_ip=f"203.0.113.{i}", floating_ip_address=f"203.0.113.{i}",
                                 project_id="proj-a", external_network_id="ext", status="DOWN") for i in (10, 11)])
        db.commit()
    return networking


def add(api, fip="f-10", **body):
    return api.client.post(f"/floatingips/{fip}/port_forwardings", json={"external_port": 8022, "internal_port": 22, "internal_ip_address": "10.0.1.5", **body})


def ok(r):
    assert r.status_code < 300, r.text
    return r.json() if r.content else None


def shown(api, fip="f-10"):
    return ok(api.client.get(f"/floating-ips/{fip}"))


def test_rules_reach_ovn_and_leave_it(api):
    ssh, web = ok(add(api)), ok(add(api, external_port=80, internal_port=8080, internal_ip_address="10.0.1.6"))
    dns = ok(add(api, protocol="udp", external_port=53, internal_port=53))
    assert ssh["internal_port_id"] == "p-a-web"
    on = {"router-a", "net-a"}
    assert api.nb.lbs == {"pf-f-10-tcp": ("tcp", {"203.0.113.10:8022": "10.0.1.5:22", "203.0.113.10:80": "10.0.1.6:8080"}, on),
                          "pf-f-10-udp": ("udp", {"203.0.113.10:53": "10.0.1.5:53"}, on)}
    assert (shown(api)["status"], shown(api)["router_id"]) == ("ACTIVE", "r-a")
    assert api.nb.announced == {"lsp-router-a-external": ["203.0.113.10"]}   # the external network learns where it is
    ok(api.client.delete(f"/floatingips/f-10/port_forwardings/{dns['id']}"))
    ok(api.client.delete(f"/floatingips/f-10/port_forwardings/{ssh['id']}"))
    assert api.nb.lbs == {"pf-f-10-tcp": ("tcp", {"203.0.113.10:80": "10.0.1.6:8080"}, on)}
    ok(api.client.delete(f"/floatingips/f-10/port_forwardings/{web['id']}"))
    assert api.nb.lbs == {} and api.nb.announced == {}
    assert (shown(api)["status"], shown(api)["router_id"]) == ("DOWN", None)   # the router may lose its gateway again


def test_the_address_is_one_of_the_project_behind_a_router_with_a_gateway(api):
    assert add(api, internal_ip_address="10.0.1.99").status_code == 404
    assert add(api, internal_ip_address="10.0.2.5").status_code == 404   # a server of another project
    assert add(api, internal_ip_address=None, internal_port_id="p-b-web").status_code == 404
    with api.db.SessionLocal() as db:
        db.get(api.models.Router, "r-a").external_network_id = None
        db.commit()
    assert add(api).status_code == 409
    assert api.nb.lbs == {} and ok(api.client.get("/floatingips/f-10/port_forwardings")) == {"port_forwardings": []}


def test_an_address_that_two_networks_have_needs_the_port(api):
    m = api.models
    with api.db.SessionLocal() as db:
        db.add_all([m.Network(id="n-c", name="other", project_id="proj-a"), m.Subnet(id="s-c", name="sub-c", network_id="n-c", cidr="10.0.1.0/24", gateway="10.0.1.1"),
                    server_port(m, "a", "twin", "10.0.1.5", network_id="n-c", subnet_id="s-c", mac_address="02:00:00:00:09:09")])
        db.commit()
    assert ok(add(api, external_port=79))["internal_port_id"] == "p-a-web"   # the other one has no router
    with api.db.SessionLocal() as db:
        db.add_all([m.Router(id="r-c", name="rtr-c", _ovn_name="router-c", project_id="proj-a", external_network_id="ext"), interface(m, "r-c", "s-c", "10.0.1.1/24")])
        db.commit()
    r = add(api)
    assert r.status_code == 409 and "internal_port_id" in r.text
    assert ok(add(api, internal_ip_address=None, internal_port_id="p-a-web"))["internal_ip_address"] == "10.0.1.5"
    assert add(api, external_port=81, internal_port_id="p-a-web", internal_ip_address="10.0.1.77").status_code == 400


def test_a_floating_ip_has_rules_or_a_server_not_both(api):
    ok(api.client.post("/floating-ips/f-11/associate", json={"port": "p-a-web"}))
    assert add(api, "f-11").status_code == 409
    ok(add(api))
    assert api.client.post("/floating-ips/f-10/associate", json={"port": "p-a-web"}).status_code == 409
    assert api.nb.lbs.keys() == {"pf-f-10-tcp"}


def test_a_port_in_use_and_nonsense_are_refused(api):
    ok(add(api))
    assert add(api).status_code == 409
    assert add(api, external_port=0).status_code in (400, 422) and add(api, protocol="icmp").status_code in (400, 422)


def test_a_deleted_server_or_floating_ip_takes_its_rules_along(api):
    ok(add(api))
    ok(add(api, external_port=80, internal_ip_address="10.0.1.6"))
    api.who["role"] = "admin"   # a member deletes the server
    ok(api.client.delete("/ports/p-a-web"))
    assert [r["external_port"] for r in ok(api.client.get("/floatingips/f-10/port_forwardings"))["port_forwardings"]] == [80]
    assert api.nb.lbs["pf-f-10-tcp"][1] == {"203.0.113.10:80": "10.0.1.6:22"}
    ok(api.client.delete("/floating-ips/f-10"))
    assert api.nb.lbs == {}
    with api.db.SessionLocal() as db:
        assert db.query(api.models.PortForwarding).count() == 0


def test_the_interface_that_leads_to_the_server_stays_while_a_rule_needs_it(api):
    ok(add(api))
    assert api.client.delete("/routers/r-a/interfaces/s-a").status_code == 409


def test_when_ovn_refuses_nothing_is_stored(api, monkeypatch):
    from fastapi import HTTPException

    def refuse(*args, **kwargs):
        if "load_balancer" in args:
            raise HTTPException(status_code=502, detail="ovn-nbctl failed")
        return api.nb(*args, **kwargs)
    monkeypatch.setattr(api.ovn_cli, "ovn", refuse)
    assert add(api).status_code == 502
    assert ok(api.client.get("/floatingips/f-10/port_forwardings")) == {"port_forwardings": []} and shown(api)["status"] == "DOWN"


def test_rules_of_before_start_to_work(api):
    """Up to 1.0 a rule was stored and never reached OVN."""
    m = api.models
    with api.db.SessionLocal() as db:
        db.add_all([m.PortForwarding(id="old", floatingip_id="f-10", protocol="tcp", external_port=8022, internal_port=22, internal_ip_address="10.0.1.5"),
                    m.PortForwarding(id="lost", floatingip_id="f-11", protocol="tcp", external_port=80, internal_port=80, internal_ip_address="10.9.9.9")])
        db.commit()
    api.bootstrap.bootstrap_port_forwardings()
    assert api.nb.lbs == {"pf-f-10-tcp": ("tcp", {"203.0.113.10:8022": "10.0.1.5:22"}, {"router-a", "net-a"})}
    assert shown(api)["status"] == "ACTIVE" and shown(api, "f-11")["status"] == "DOWN"
