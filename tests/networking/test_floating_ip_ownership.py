"""A floating IP goes only to a port its owner can see, through the router that joins the port's subnet to the floating
IP's external network, and its address always comes from an external network."""
import logging

import pytest
from fastapi.testclient import TestClient


class Nat:
    """The NAT rows of a northbound database. As ovn-nbctl: a second row for one external IP on a router is an error."""

    def __init__(self):
        self.rows = {}   # (router, external ip) -> logical ip

    def __call__(self, *args, **kwargs):
        words = [a for a in args if not a.startswith("--")]
        if words[0] == "lr-nat-add" and words[2] == "dnat_and_snat":
            key = (words[1], words[3])
            assert self.rows.get(key, words[4]) == words[4], "a NAT with this external_ip already exists"
            self.rows[key] = words[4]
        elif words[0] == "lr-nat-del" and words[2] == "dnat_and_snat":
            self.rows.pop((words[1], words[3]), None)
        return ""


@pytest.fixture
def api(networking, monkeypatch):
    from shared.auth_middleware import require_auth, require_user_or_internal

    who = {"project_id": "proj-a", "role": "member"}
    for dep in (require_auth, require_user_or_internal):
        networking.app.dependency_overrides[dep] = lambda: who
    networking.who, networking.nat = who, Nat()
    monkeypatch.setattr(networking.ovn_cli, "ovn", networking.nat)
    monkeypatch.setattr(networking.events, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    networking.client = TestClient(networking.app)
    m = networking.models

    def side(p, third):   # one project: a network, a subnet, a router on it with a gateway, a server's port
        return [m.Network(id=f"n-{p}", name="net", project_id=f"proj-{p}"),
                m.Subnet(id=f"s-{p}", name="sub", network_id=f"n-{p}", cidr=f"10.0.{third}.0/24", gateway=f"10.0.{third}.1"),
                m.Router(id=f"r-{p}", name="rtr", _ovn_name=f"router-{p}", project_id=f"proj-{p}", external_network_id="ext"),
                interface(m, f"r-{p}", f"s-{p}", f"10.0.{third}.1/24")]

    with networking.db.SessionLocal() as db:
        db.add(m.Network(id="ext", name="public", external=True, provider_cidr="203.0.113.0/24", gateway_ip="203.0.113.1",
                         allocation_start="203.0.113.10", allocation_end="203.0.113.99"))
        db.add(m.Network(id="ext2", name="public2", external=True, provider_cidr="198.51.100.0/24", gateway_ip="198.51.100.1",
                         allocation_start="198.51.100.10", allocation_end="198.51.100.99"))
        db.add_all(side("b", 2))   # the other project is older: "the oldest router of the cloud" would be its router
        db.commit()
        db.add_all(side("a", 1))
        db.add_all([server_port(m, "a", "web", "10.0.1.5"), server_port(m, "b", "web", "10.0.2.5"), server_port(m, "b", "db", "10.0.2.6")])
        db.add(m.FloatingIP(id="f-a", name="fip-a", floating_ip="203.0.113.10", floating_ip_address="203.0.113.10",
                            project_id="proj-a", external_network_id="ext", status="DOWN"))
        db.commit()
    return networking


def interface(m, router, subnet, address):
    return m.RouterInterface(router_id=router, subnet_id=subnet, router_port_name=f"lrp-{router}-{subnet}",
                             switch_port_name=f"lsp-{router}-{subnet}", mac_address="02:00:00:00:00:01", ip_address=address)


def server_port(m, project, name, ip, **extra):
    sid = f"{project * 8}-{name}"
    return m.Port(**{"id": f"p-{project}-{name}", "name": f"{name}-{sid[:8]}-port", "network_id": f"n-{project}", "subnet_id": f"s-{project}",
                     "mac_address": f"02:00:00:00:{ip.split('.')[2]}:{ip.split('.')[3]}", "ip_address": ip, "fixed_ip": ip,
                     "device_id": sid, "device_owner": "compute:instance", "project_id": f"proj-{project}", **extra})


def add(api, *rows):
    with api.db.SessionLocal() as db:
        db.add_all(rows)
        db.commit()


def associate(api, **body):
    return api.client.post("/floating-ips/f-a/associate", json=body)


@pytest.mark.parametrize("body", [
    {"port": "p-b-db"}, {"port": "db-bbbbbbbb-port"}, {"server": "bbbbbbbb-db"}, {"server": "db"},
    {"port": "p-b-db", "router": "r-b"}, {"server": "d_"}])
def test_another_projects_server_looks_as_if_it_did_not_exist(api, body):
    r = associate(api, **body)

    assert r.status_code == 404, r.text
    assert api.nat.rows == {}
    assert api.client.get("/floating-ips/f-a").json()["port_id"] is None


def test_the_name_is_a_name_not_a_pattern(api):
    assert associate(api, server="%").status_code == 404
    assert associate(api, server="w_b").status_code == 404


def test_a_server_name_means_the_callers_own_server(api):
    r = associate(api, server="web")

    assert r.status_code == 200, r.text
    assert r.json()["port_id"] == "p-a-web"
    assert api.nat.rows == {("router-a", "203.0.113.10"): "10.0.1.5"}


def test_a_server_name_does_not_match_a_longer_one(api):
    add(api, server_port(api.models, "a", "api-2", "10.0.1.9"))

    assert associate(api, server="api").status_code == 404


def test_an_admin_reaches_any_server_by_id_and_an_ambiguous_name_is_refused(api):
    api.who.update(role="admin", project_id="admin")

    assert associate(api, server="web").status_code == 409
    r = associate(api, server="bbbbbbbb-db")
    assert r.status_code == 200, r.text
    assert api.nat.rows == {("router-b", "203.0.113.10"): "10.0.2.6"}


def test_the_router_is_the_one_on_the_ports_subnet(api):
    r = associate(api, port="p-a-web")

    assert r.status_code == 200, r.text
    assert r.json()["router_id"] == "r-a"


def test_a_port_without_a_subnet_id_is_placed_by_its_address(api):
    add(api, server_port(api.models, "a", "old", "10.0.1.7", subnet_id=None))

    r = associate(api, port="p-a-old")

    assert r.status_code == 200, r.text
    assert r.json()["router_id"] == "r-a"


@pytest.mark.parametrize("ref", ["r-a", "rtr"])
def test_a_named_router_is_taken_when_it_fits(api, ref):
    assert associate(api, port="p-a-web", router=ref).json()["router_id"] == "r-a"


def test_a_router_that_does_not_join_the_two_is_refused(api):
    add(api, api.models.Router(id="r-a2", name="other", project_id="proj-a", external_network_id="ext"))

    assert associate(api, port="p-a-web", router="other").status_code == 409
    assert associate(api, port="p-a-web", router="r-b").status_code == 404   # another project's: not even that it exists
    assert api.nat.rows == {}


def test_a_router_to_another_external_network_does_not_fit(api):
    with api.db.SessionLocal() as db:
        db.get(api.models.Router, "r-a").external_network_id = "ext2"
        db.commit()

    r = associate(api, port="p-a-web")

    assert r.status_code == 409 and "router" in r.json()["detail"]


def test_on_a_shared_network_the_network_owners_router_serves_the_port(api):
    with api.db.SessionLocal() as db:
        db.get(api.models.Network, "n-b").shared = True
        db.commit()
    add(api, server_port(api.models, "a", "guest", "10.0.2.50", network_id="n-b", subnet_id="s-b"))

    r = associate(api, port="p-a-guest")

    assert r.status_code == 200, r.text
    assert api.nat.rows == {("router-b", "203.0.113.10"): "10.0.2.50"}


def test_moving_a_floating_ip_leaves_no_nat_row_behind(api):
    m = api.models
    add(api, m.Subnet(id="s-a2", name="sub2", network_id="n-a", cidr="10.0.3.0/24", gateway="10.0.3.1"),
        m.Router(id="r-a2", name="rtr2", _ovn_name="router-a2", project_id="proj-a", external_network_id="ext"),
        server_port(m, "a", "same", "10.0.1.8"), server_port(m, "a", "far", "10.0.3.8", subnet_id="s-a2"))
    add(api, interface(m, "r-a2", "s-a2", "10.0.3.1/24"))
    assert associate(api, port="p-a-web").status_code == 200

    assert associate(api, port="p-a-same").status_code == 200   # the same router
    assert api.nat.rows == {("router-a", "203.0.113.10"): "10.0.1.8"}
    assert associate(api, port="p-a-far").status_code == 200    # another router
    assert api.nat.rows == {("router-a2", "203.0.113.10"): "10.0.3.8"}


def test_a_refused_move_keeps_the_floating_ip_where_it_was(api):
    associate(api, port="p-a-web")

    assert associate(api, port="p-b-db").status_code == 404

    assert api.nat.rows == {("router-a", "203.0.113.10"): "10.0.1.5"}


def test_creating_one_with_a_port_uses_the_ports_router(api):
    r = api.client.post("/floating-ips", json={"external_network": "public", "fixed_port": "p-a-web"})

    assert r.status_code == 201, r.text
    assert (r.json()["router_id"], r.json()["status"], r.json()["fixed_ip_address"]) == ("r-a", "ACTIVE", "10.0.1.5")
    assert api.nat.rows == {("router-a", r.json()["floating_ip"]): "10.0.1.5"}


def test_creating_one_for_a_port_no_router_serves_stores_nothing(api):
    r = api.client.post("/floating-ips", json={"external_network": "public2", "fixed_port": "p-a-web"})

    assert r.status_code == 409, r.text
    assert len(api.client.get("/floating-ips").json()["items"]) == 1


@pytest.mark.parametrize("address", ["203.0.113.10", "203.0.113.1", "8.8.8.8"])
def test_an_address_needs_its_external_network(api, address):
    r = api.client.post("/floating-ips", json={"floating_ip": address})

    assert r.status_code == 400 and "external_network" in r.json()["detail"]


def test_another_projects_floating_ip_of_the_same_name_is_not_in_the_way(api):
    add(api, api.models.FloatingIP(id="f-b", name="fip-a", floating_ip="203.0.113.20", project_id="proj-b", external_network_id="ext"))

    assert api.client.get("/floating-ips/fip-a").json()["id"] == "f-a"
    assert api.client.post("/floating-ips/fip-a/associate", json={"port": "p-a-web"}).status_code == 200


def test_start_names_the_floating_ips_an_older_version_misplaced(api, caplog):
    m = api.models
    add(api, m.FloatingIP(id="f-1", name="x1", floating_ip="203.0.113.31", project_id="proj-a", port_id="p-b-db", router_id="r-b"),
        m.FloatingIP(id="f-2", name="x2", floating_ip="203.0.113.32", project_id="proj-a", port_id="p-a-web", router_id="r-b"),
        m.FloatingIP(id="f-3", name="x3", floating_ip="203.0.113.33", project_id="proj-a", port_id="p-a-web", router_id="r-a"))

    with caplog.at_level(logging.WARNING):
        api.bootstrap.report_misplaced_floating_ips()

    text = caplog.text
    assert "203.0.113.31" in text and "another project" in text
    assert "203.0.113.32" in text and "does not serve" in text
    assert "203.0.113.33" not in text and "203.0.113.10" not in text
    assert api.nat.rows == {}   # only named: an administrator may have placed them on purpose


def test_deleting_the_port_releases_the_floating_ip(api):
    """Its NAT row would point at an address the next port on the subnet gets."""
    add(api, api.models.Port(id="p-free", name="free", network_id="n-a", subnet_id="s-a", mac_address="02:00:00:00:01:07", ip_address="10.0.1.7",
                             fixed_ip="10.0.1.7", project_id="proj-a"))
    assert associate(api, port="p-free").status_code == 200

    assert api.client.delete("/ports/p-free").status_code == 200

    shown = api.client.get("/floating-ips/f-a").json()
    assert api.nat.rows == {} and (shown["port_id"], shown["status"]) == (None, "DOWN")


def test_an_event_belongs_to_the_owner_and_names_the_admin_who_acted(api, monkeypatch):
    sent = []
    monkeypatch.setattr(api.events, "_rpc", type("Rpc", (), {"publish_event": lambda self, *a: sent.append(a)})())
    api.who.update(sub="root", project_id="proj-adm", role="admin")
    for r in (api.client.post("/floating-ips/f-a/associate", json={"port": "p-a-web"}), api.client.post("/floating-ips/f-a/disassociate"),
              api.client.delete("/floating-ips/f-a"), api.client.delete("/routers/r-a")):
        assert r.status_code == 200, r.text
    assert [name.removeprefix("network.") for name, _ in sent] == ["floating_ip.associate", "floating_ip.disassociate", "floating_ip.delete", "router.delete"]
    assert {(p["project_id"], p["user_id"], p["actor_project_id"]) for _, p in sent} == {("proj-a", "root", "proj-adm")}


def test_the_name_that_an_address_leads_back_to(api, monkeypatch):
    sent, gone = [], []
    names = api.routers.floating_ips.dns_names
    monkeypatch.setattr(names, "register", lambda owner, pid, fqdn, rtype, records, scope="public": sent.append((owner.split(":")[0], pid, fqdn, rtype, records, scope)))
    monkeypatch.setattr(names, "unregister", gone.append)
    r = api.client.patch("/floating-ips/f-a", json={"ptr": "Mail.Example.com."})
    assert (r.status_code, r.json()["ptr"]) == (200, "mail.example.com")
    assert sent[-1] == ("floating_ip_ptr", "proj-a", "10.113.0.203.in-addr.arpa", "PTR", ["mail.example.com."], "reverse")
    sent.clear()
    assert api.client.patch("/floating-ips/f-a", json={}).json()["ptr"] == "mail.example.com" and sent == []
    assert api.client.patch("/floating-ips/f-a", json={"ptr": "not a name"}).status_code == 422
    assert api.client.patch("/floating-ips/f-a", json={"ptr": None}).json()["ptr"] is None
    assert sent[-1][4] == ["203-0-113-10.compute.cloud.lab."]
    api.who["project_id"] = "proj-b"
    assert api.client.patch("/floating-ips/f-a", json={"ptr": "evil.example.com"}).status_code == 404
    api.who["project_id"] = "proj-a"
    assert api.client.delete("/floating-ips/f-a").status_code == 200 and gone == ["floating_ip:f-a", "floating_ip_ptr:f-a"]
