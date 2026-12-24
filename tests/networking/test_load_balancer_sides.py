"""An address that moves between two nodes: the VIP is a virtual port of OVN, and the traffic arrives at the port of the side that has it."""
import json

import pytest
from tests.networking.test_load_balancer_ports import ON_BEHALF, TOKEN, WEB, groups, net, put, rules, text  # noqa: F401

VRRP = {"protocol": "vrrp", "remote_ip_prefix": "10.3.0.9/32"}


@pytest.fixture
def two(net, monkeypatch):  # noqa: F811
    monkeypatch.setenv("ANTI_SPOOFING", "enforce")
    net.sides = []
    for n in "ab":
        r = net.api.post("/ports", json={"name": f"side-{n}", "network": "net-p2", "device_owner": "cloudx:loadbalancer:side", "device_id": net.port["id"]}, headers=ON_BEHALF)
        assert r.status_code == 201, r.text
        net.sides.append(r.json())
    net.calls.clear()
    return net


def show(net, port):  # noqa: F811
    return net.api.get(f"/ports/{port['id']}").json()


def test_the_address_is_virtual_and_both_sides_may_have_it(two):
    r = put(two, "virtual", {"virtual": True})
    assert r.status_code == 200, r.text
    vip, (a, b) = two.port, two.sides
    done = "\n".join(text(two))
    parents = ",".join(sorted(p["logical_port_name"] for p in (a, b)))
    assert f"lsp-set-type {vip['logical_port_name']} virtual" in done
    assert f'options:virtual-ip="{vip["fixed_ip"]}"' in done and f'options:virtual-parents="{parents}"' in done
    for side in (a, b):   # OVN itself answers only for the side's own address; the keepalived there answers for the VIP
        assert f"lsp-set-port-security {side['logical_port_name']} {side['mac_address']} {side['fixed_ip']} {vip['fixed_ip']}" in done
        with two.db.SessionLocal() as db:
            port = db.get(two.models.Port, side["id"])
            assert two.port_security.lsp_addresses(port) == [f"{side['mac_address']} {side['fixed_ip']}"]


def test_the_reconciler_agrees(two, monkeypatch):
    put(two, "virtual", {"virtual": True})
    with two.db.SessionLocal() as db:
        ports = db.query(two.models.Port).all()
        state = [[p.ovn_name, ["set", two.port_security.entries(p)]] for p in ports]
        monkeypatch.setattr(two.port_security, "_find", lambda table, columns: state if table == "Logical_Switch_Port" else [])
        two.calls.clear()
        two.port_security.reconcile(db)
    assert two.calls == []


def test_back_to_one_node(two):
    put(two, "virtual", {"virtual": True})
    two.calls.clear()
    assert put(two, "virtual", {"virtual": False}).status_code == 200
    lsp, done = two.port["logical_port_name"], "\n".join(text(two))
    assert f"lsp-set-type {lsp}" in done and "virtual-ip" in done and "virtual-parents" in done
    assert f"lsp-set-port-security {lsp} {two.port['mac_address']} {two.port['fixed_ip']}" in done


def test_an_address_without_sides_does_not_become_virtual(net):  # noqa: F811
    assert put(net, "virtual", {"virtual": True}).status_code == 409


def test_the_groups_of_the_address_are_those_of_the_sides(two):
    """The traffic to the VIP leaves OVN at a side: only the groups there count."""
    r = put(two, "ingress", {"rules": [WEB, VRRP]})
    assert r.status_code == 200, r.text
    mine = groups(two)[0]["id"]
    assert all(show(two, s)["security_group_ids"] == [mine] for s in two.sides)
    assert ("vrrp", None, "10.3.0.9/32") in rules(two)
    assert any("ip.proto == 112 && ip4.src == 10.3.0.9/32" in c for c in text(two))
    pid = two.port["id"]
    assert two.api.post(f"/ports/{pid}/security-groups", json={"security_group_ids": [mine, "sg-p2"]}).status_code == 200
    assert all(set(show(two, s)["security_group_ids"]) == {mine, "sg-p2"} for s in two.sides)
    assert two.api.post(f"/ports/{pid}/security-groups/clear").status_code == 200
    assert all(not show(two, s)["security_group_ids"] for s in two.sides)


def test_a_side_that_comes_later_gets_the_groups_too(two):
    put(two, "ingress", {"rules": [WEB]})
    late = two.api.post("/ports", json={"name": "side-c", "network": "net-p2", "device_owner": "cloudx:loadbalancer:side", "device_id": two.port["id"]}, headers=ON_BEHALF).json()
    put(two, "ingress", {"rules": [WEB]})
    assert show(two, late)["security_group_ids"] == [groups(two)[0]["id"]]


def test_the_rules_of_the_sides_need_an_address(two):
    assert put(two, "ingress", {"rules": [{"protocol": "vrrp", "remote_ip_prefix": "nope"}]}).status_code == 422
    assert put(two, "ingress", {"rules": [{"protocol": "tcp", "remote_ip_prefix": "10.0.0.0/8"}]}).status_code == 422   # tcp needs a port


def test_users_leave_a_side_alone(two):
    pid = two.sides[0]["id"]
    for method, path, body in (("POST", f"/ports/{pid}/security-groups", {"security_group_ids": ["sg-p2"]}), ("POST", f"/ports/{pid}/security-groups/clear", {}),
                               ("POST", f"/ports/{pid}/security/disable", {}), ("POST", f"/ports/{pid}/security/enable", {}),
                               ("PUT", f"/ports/{pid}", {"allowed_address_pairs": []}), ("DELETE", f"/ports/{pid}", None)):
        assert two.api.request(method, path, json=body).status_code in (403, 409), path
    assert two.api.post("/ports", json={"name": "x", "network": "net-p2", "device_owner": "cloudx:loadbalancer:side"}).status_code == 403


def test_each_side_is_on_its_own_node(two):
    pid = two.sides[0]["id"]
    assert two.api.put(f"/internal/ports/{pid}/chassis", json={"chassis": "c-1"}, headers=TOKEN).status_code == 200
    assert two.api.put(f"/internal/ports/{pid}/ingress", json={"rules": []}, headers=TOKEN).status_code == 409   # it follows the VIP
    assert json.dumps(text(two)).count("requested-chassis") == 1


def test_the_address_of_file_shares_is_on_one_node(two):
    port = two.api.post("/ports", json={"name": "fs", "network": "net-p2", "device_owner": "cloudx:fileshare"}, headers=TOKEN).json()
    assert two.api.put(f"/internal/ports/{port['id']}/chassis", json={"chassis": "c-2"}, headers=TOKEN).status_code == 200
    assert 'requested-chassis="c-2"' in "\n".join(text(two))
