"""Names of ports: in OVN for the network itself, and in dns-api when the network has a dns_domain."""
import pytest

from tests.networking.test_ovn_object_names import ONE, TWO, as_, network, ok, ovn_api


class Dns:
    """OVN's DNS table: one row per switch. `find` answers as ovn-nbctl: a whole record, unless --columns=_uuid."""

    def __init__(self, ovn):
        self.ovn, self.rows, self.lookups = ovn, {}, []

    def __call__(self, *args, **kwargs):
        words = [a for a in args if not a.startswith("--")]
        if words[:2] == ["find", "DNS"]:
            switch = words[2].split("=", 1)[1]
            if switch not in self.rows:
                return ""
            bare = "--bare" in args and "--columns=_uuid" in args
            return f"uuid-{switch}" if bare else f"_uuid               : uuid-{switch}\nexternal_ids        : {{ls={switch}}}\n"
        if len(words) > 1 and words[1] == "DNS":
            if words[0] == "create":
                switch = next(w for w in words if w.startswith("external_ids:ls=")).split("=", 1)[1]
                self.rows[switch] = {}
                self._set(switch, words[2:])
                return f"uuid-{switch}"
            switch = words[2].removeprefix("uuid-")
            assert switch in self.rows, f"no DNS row {words[2]}"
            if words[0] == "set":
                self._set(switch, words[3:])
            elif words[0] == "remove":
                self.rows[switch].pop(words[4].strip('"'), None)
            elif words[0] == "destroy":
                del self.rows[switch]
            return ""
        return self.ovn(*args, **kwargs)

    def _set(self, switch, words):
        for w in words:
            if w.startswith("records:"):
                host, value = w.removeprefix("records:").split("=", 1)
                self.rows[switch][host.strip('"')] = value.strip('"')


@pytest.fixture
def api(networking, monkeypatch):
    api = ovn_api(networking, monkeypatch)
    api.dns = Dns(api.ovn)
    monkeypatch.setattr(networking.ovn_cli, "ovn", api.dns)
    api.zone = {}   # owner -> (project, fqdn, type, records, scope)
    monkeypatch.setattr("shared.dns_names.register",
                        lambda owner, project, fqdn, rtype, records, scope="public": api.zone.__setitem__(owner, (project, fqdn, rtype, records, scope)))
    monkeypatch.setattr("shared.dns_names.unregister", lambda owner: api.zone.pop(owner, None))
    return api


def make(api, net, name, dns_name=None, who=ONE, **extra):
    as_(api, who)
    return ok(api.client.post("/ports", json={"name": name, "network": net["id"], "dns_name": dns_name, **extra}))


def hosts(api, net):
    return api.dns.rows.get(net["ovn_name"], {})


def with_domain(api, net, domain="Example.com."):
    as_(api, ONE)
    return ok(api.client.put(f"/networks/{net['id']}", json={"dns_domain": domain}))


def test_every_name_on_a_network_is_known_in_ovn_and_goes_with_its_port(api):
    net = network(api, ONE)
    web, db = make(api, net, "p1", "web"), make(api, net, "p2", "DB-1")

    assert hosts(api, net) == {"web": web["fixed_ip"], "db-1": db["fixed_ip"]}
    ok(api.client.delete(f"/ports/{web['id']}"))
    assert hosts(api, net) == {"db-1": db["fixed_ip"]}


def test_a_name_can_be_set_changed_and_cleared(api):
    net = network(api, ONE)
    port = make(api, net, "p1")
    assert ok(api.client.put(f"/ports/{port['id']}", json={"dns_name": "web"}))["dns_name"] == "web"
    ok(api.client.put(f"/ports/{port['id']}", json={"dns_name": "www"}))
    assert hosts(api, net) == {"www": port["fixed_ip"]}
    ok(api.client.put(f"/ports/{port['id']}", json={"name": "renamed"}))   # another field leaves it alone
    assert hosts(api, net) == {"www": port["fixed_ip"]}
    assert ok(api.client.put(f"/ports/{port['id']}", json={"dns_name": None}))["dns_name"] is None
    assert hosts(api, net) == {}


def test_a_second_port_does_not_take_a_name_over_and_gets_it_when_it_is_free(api):
    """On a shared network this would answer another project's queries."""
    net = network(api, ONE)
    ok(api.client.post("/rbac-policies", json={"object_type": "network", "object_id": net["id"], "action": "access_as_shared", "target_project": "proj-2"}))
    first, second = make(api, net, "p1", "db"), make(api, net, "p1", "db", who=TWO)

    assert hosts(api, net) == {"db": first["fixed_ip"]}
    as_(api, ONE)
    ok(api.client.delete(f"/ports/{first['id']}"))
    assert hosts(api, net) == {"db": second["fixed_ip"]}


@pytest.mark.parametrize("name", ["a.b", "-x", "x-", "a b", 'x"y', "x" * 64, "*", "ü"])
def test_a_name_must_be_a_dns_label(api, name):
    net = network(api, ONE)
    assert api.client.post("/ports", json={"name": "p", "network": net["id"], "dns_name": name}).status_code == 422
    port = make(api, net, "p1")
    assert api.client.put(f"/ports/{port['id']}", json={"dns_name": name}).status_code == 422


def test_the_domain_of_a_network_is_checked_shown_and_cleared(api):
    net = network(api, ONE)
    for bad in ("nodot", "bad name.com", "-x.com"):
        assert api.client.put(f"/networks/{net['id']}", json={"dns_domain": bad}).status_code == 422
    assert with_domain(api, net)["dns_domain"] == "example.com"
    ok(api.client.put(f"/networks/{net['id']}", json={"qos_policy_id": None}))
    assert api.client.get(f"/networks/{net['id']}").json()["dns_domain"] == "example.com"
    assert with_domain(api, net, None)["dns_domain"] is None
    assert ok(api.client.post("/networks", json={"name": "n2", "dns_domain": "example.org"}))["dns_domain"] == "example.org"


def test_with_a_domain_the_name_goes_to_the_projects_zone(api):
    net = network(api, ONE)
    with_domain(api, net)
    port = make(api, net, "p1", "web")

    assert api.zone == {f"port:{port['id']}": ("proj-1", "web.example.com", "A", [port["fixed_ip"]], "user")}
    assert port["dns_domain"] == "example.com" and port["dns_assignment"][0]["fqdn"] == "web.example.com."
    ok(api.client.put(f"/ports/{port['id']}", json={"dns_name": "www"}))
    assert [v[1] for v in api.zone.values()] == ["www.example.com"]
    ok(api.client.delete(f"/ports/{port['id']}"))
    assert api.zone == {}


def test_without_a_domain_or_a_name_dns_api_is_not_asked(api, monkeypatch):
    def no(*a, **k):
        raise AssertionError("dns-api was asked")
    monkeypatch.setattr("shared.dns_names.register", no)
    monkeypatch.setattr("shared.dns_names.unregister", no)
    net = network(api, ONE)
    port = make(api, net, "p1", "web")
    ok(api.client.delete(f"/ports/{port['id']}"))
    with_domain(api, net)
    ok(api.client.delete(f"/ports/{make(api, net, 'p2')['id']}"))


def test_an_ipv6_address_gets_a_record_of_its_own(api):
    as_(api, ONE)
    net = ok(api.client.post("/networks", json={"name": "v6", "dns_domain": "example.com"}))
    sub = ok(api.client.post("/subnets", json={"name": "v6-s", "network": net["id"], "cidr": "fd00:1::/64", "ip_version": 6, "gateway": "fd00:1::1"}))
    port = make(api, net, "p1", "web", fixed_ips=[{"subnet_id": sub["id"]}])

    assert api.zone == {f"port_v6:{port['id']}": ("proj-1", "web.example.com", "AAAA", [port["ipv6_address"]], "user")}
    assert hosts(api, net) == {"web": port["ipv6_address"]}
    ok(api.client.delete(f"/ports/{port['id']}"))
    assert api.zone == {}


def test_changing_the_domain_moves_the_names_of_the_ports_it_has(api):
    net = network(api, ONE)
    port, _ = make(api, net, "p1", "web"), make(api, net, "p2")
    with_domain(api, net)
    assert [v[1] for v in api.zone.values()] == ["web.example.com"]
    with_domain(api, net, "example.org")
    assert api.zone == {f"port:{port['id']}": ("proj-1", "web.example.org", "A", [port["fixed_ip"]], "user")}
    with_domain(api, net, None)
    assert api.zone == {}


def test_a_guest_on_a_shared_network_is_registered_for_its_own_project(api):
    net = network(api, ONE)
    ok(api.client.post("/rbac-policies", json={"object_type": "network", "object_id": net["id"], "action": "access_as_shared", "target_project": "proj-2"}))
    with_domain(api, net)
    make(api, net, "g", "guest", who=TWO)
    assert [v[0] for v in api.zone.values()] == ["proj-2"]


def test_a_deleted_network_leaves_no_dns_row(api):
    net = network(api, ONE)
    port = make(api, net, "p1", "web")
    for path in (f"/ports/{port['id']}", f"/subnets/{net['subnets'][0]}", f"/networks/{net['id']}"):
        ok(api.client.delete(path))
    assert api.dns.rows == {}


def test_a_name_that_starts_with_a_digit_is_quoted_for_ovn(networking, monkeypatch):
    """ovn-nbctl reads an unquoted 1web as a broken number."""
    seen = []
    monkeypatch.setattr(networking.ovn_cli, "ovn", lambda *a, **k: seen.append(a) or ("uuid-1" if "find" in a else ""))
    networking.ovn_cli._ovn_register_dns("ls", "1web", "10.0.0.5 fd00::5")
    networking.ovn_cli._ovn_unregister_dns("ls", "1web")
    assert [a for a in seen if "find" not in a] == [("set", "DNS", "uuid-1", 'records:"1web"="10.0.0.5 fd00::5"'),
                                                   ("remove", "DNS", "uuid-1", "records", '"1web"')]
