"""A QoS policy on a network, a floating IP and a router: which OVN QoS rows each one makes, and when they come and go."""
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient


class Ovn:
    def __init__(self):
        self.calls, self.found, self.fail_on = [], [], None

    def __call__(self, *args, **kwargs):
        self.calls.append(list(args))
        if self.fail_on and self.fail_on in args:
            raise HTTPException(status_code=502, detail="ovn-nbctl failed")
        if "find" in args and "QoS" in args:
            return "\n\n".join(f"_uuid               : {u}" for u in self.found)
        return ""

    def creates(self):
        """Every QoS row created, as (switch it hangs on, direction, match, rate)."""
        out = []
        for c in self.calls:
            if "create" in c and "QoS" in c:
                field = lambda name: next(a.split("=", 1)[1] for a in c if a.startswith(name + "="))
                rate = next((a.split("=")[1] for a in c if a.startswith("bandwidth:rate=")), None)
                out.append((c[c.index("Logical_Switch") + 1], field("direction"), field("match"), rate))
        return out

    def removes(self):
        return [c for c in self.calls if "qos_rules" in c and "remove" in c]

    def finds(self):
        return [next(a for a in c if a.startswith("external_ids:")) for c in self.calls if "find" in c and "QoS" in c]


@pytest.fixture
def api(networking, monkeypatch):
    from shared.auth_middleware import require_auth

    who = {"project_id": "proj-1", "role": "admin"}
    networking.app.dependency_overrides[require_auth] = lambda: who
    ovn = Ovn()
    monkeypatch.setattr(networking.ovn_cli, "ovn", ovn)
    monkeypatch.setattr(networking.events, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    networking.ovn, networking.who = ovn, who
    networking.client = TestClient(networking.app)
    with networking.db.SessionLocal() as db:
        m = networking.models
        db.add_all([
            m.Network(id="net-1", name="private-net", project_id="proj-1"),
            m.Subnet(id="sub-1", name="sub-1", network_id="net-1", cidr="10.0.0.0/24", gateway="10.0.0.1", ip_version=4),
            m.SecurityGroup(id="sg-default", name="default"),
            m.Network(id="ext-1", name="ext-net", external=True, gateway_ip="203.0.113.1", provider_cidr="203.0.113.0/24"),
            m.Router(id="r-1", name="r1", project_id="proj-1", external_network_id="ext-1"),
            m.Router(id="r-2", name="no-gw", project_id="proj-1"),
            m.RouterInterface(router_id="r-1", subnet_id="sub-1", router_port_name="lrp-1", switch_port_name="lsp-1",
                              mac_address="02:00:00:00:00:01", ip_address="10.0.0.1/24"),
            m.FloatingIP(id="fip-1", name="fip-1", floating_ip="203.0.113.10", router_id="r-1", fixed_port_id=None,
                         fixed_ip_address="10.0.0.5", project_id="proj-1"),
            m.FloatingIP(id="fip-free", name="fip-free", floating_ip="203.0.113.11", project_id="proj-1"),
        ])
        db.commit()
    return networking


def policy(api, name="gold", rules=(("egress", 800),), **extra):
    p = api.client.post("/qos/policies", json={"name": name, **extra}).json()
    for direction, kbps in rules:
        assert api.client.post(f"/qos/policies/{p['id']}/bandwidth_limit_rules",
                               json={"max_kbps": kbps, "direction": direction}).status_code == 201
    api.ovn.calls.clear()
    return p


def new_port(api, **body):
    r = api.client.post("/ports", json={"name": body.pop("name", "p1"), "network": "private-net", **body})
    assert r.status_code in (200, 201), r.text
    return r.json()


# ── network ─────────────────────────────────────────────────────────────────────

def test_a_network_policy_gives_the_ports_of_the_network_their_rows(api):
    new_port(api, name="a")
    new_port(api, name="b")
    p = policy(api, rules=(("egress", 800), ("ingress", 500)))

    r = api.client.patch("/networks/private-net", json={"qos_policy_id": p["id"]})

    assert r.status_code == 200 and r.json()["qos_policy_id"] == p["id"]
    assert sorted((sw, d) for sw, d, _, _ in api.ovn.creates()) == [("private-net", "from-lport")] * 2 + [("private-net", "to-lport")] * 2


def test_a_port_with_its_own_policy_keeps_it_when_the_network_gets_one(api):
    own = policy(api, name="own", rules=(("egress", 100),))
    net = policy(api, name="net", rules=(("egress", 900),))
    new_port(api, name="mine", qos_policy_id=own["id"])
    api.ovn.calls.clear()

    api.client.patch("/networks/private-net", json={"qos_policy_id": net["id"]})

    assert api.ovn.creates() == [] and api.ovn.removes() == []  # its rows from its own policy stay as they are
    new_port(api, name="other")  # a port without one gets the policy of the network
    assert [rate for *_, rate in api.ovn.creates()] == ["900"]


def test_ports_that_belong_to_the_network_service_get_no_rows(api):
    new_port(api, name="dhcp", device_owner="network:dhcp")
    p = policy(api)

    api.client.patch("/networks/private-net", json={"qos_policy_id": p["id"]})

    assert api.ovn.creates() == []


def test_a_port_created_later_gets_the_network_policy(api):
    p = policy(api)
    api.client.patch("/networks/private-net", json={"qos_policy_id": p["id"]})
    api.ovn.calls.clear()

    new_port(api, name="late")

    assert [rate for *_, rate in api.ovn.creates()] == ["800"]


def test_detaching_the_policy_removes_the_rows_of_the_ports(api):
    p = policy(api)
    new_port(api, name="a")
    api.client.patch("/networks/private-net", json={"qos_policy_id": p["id"]})
    api.ovn.calls.clear()
    api.ovn.found = ["row-1"]

    r = api.client.patch("/networks/private-net", json={"qos_policy_id": None})

    assert r.status_code == 200 and r.json()["qos_policy_id"] is None
    assert api.ovn.removes() and api.ovn.creates() == []


def test_a_rule_added_to_the_policy_reaches_the_ports_of_the_network(api):
    p = policy(api, rules=())
    new_port(api, name="a")
    api.client.patch("/networks/private-net", json={"qos_policy_id": p["id"]})
    api.ovn.calls.clear()

    api.client.post(f"/qos/policies/{p['id']}/bandwidth_limit_rules", json={"max_kbps": 300, "direction": "egress"})

    assert [rate for *_, rate in api.ovn.creates()] == ["300"]


def test_a_policy_of_another_project_is_not_visible_to_a_network(api):
    other = api.client.post("/qos/policies", json={"name": "theirs"}).json()
    with api.db.SessionLocal() as db:
        db.get(api.models.QosPolicy, other["id"]).project_id = "proj-2"
        db.commit()
    api.who["role"] = "member"

    r = api.client.patch("/networks/private-net", json={"qos_policy_id": other["id"]})

    assert r.status_code == 404


def test_a_policy_in_use_by_a_network_cannot_be_deleted(api):
    p = policy(api)
    api.client.patch("/networks/private-net", json={"qos_policy_id": p["id"]})

    r = api.client.delete(f"/qos/policies/{p['id']}")

    assert r.status_code == 409 and "network" in r.json()["detail"]


# ── floating IP ─────────────────────────────────────────────────────────────────

def test_a_floating_ip_policy_limits_the_traffic_of_that_address_on_the_external_switch(api):
    p = policy(api, rules=(("egress", 800), ("ingress", 500)))

    r = api.client.patch("/floating-ips/fip-1", json={"qos_policy_id": p["id"]})

    assert r.status_code == 200 and r.json()["qos_policy_id"] == p["id"]
    assert api.ovn.finds() == ["external_ids:cloudx_fip=fip-1"]
    assert api.ovn.creates() == [
        ("ext-net", "from-lport", '"inport == \\"lsp-r1-external\\" && ip4.src == 203.0.113.10"', "800"),
        ("ext-net", "to-lport", '"outport == \\"lsp-r1-external\\" && ip4.dst == 203.0.113.10"', "500"),
    ]


def test_a_floating_ip_that_is_not_associated_only_stores_the_policy(api):
    p = policy(api)

    r = api.client.patch("/floating-ips/fip-free", json={"qos_policy_id": p["id"]})

    assert r.status_code == 200 and r.json()["qos_policy_id"] == p["id"]
    assert api.ovn.creates() == [] and api.ovn.finds() == []


def test_associating_a_floating_ip_with_a_policy_creates_its_rows_and_disassociating_removes_them(api, monkeypatch):
    p = policy(api)
    api.client.patch("/floating-ips/fip-free", json={"qos_policy_id": p["id"]})
    port = new_port(api, name="vm")
    api.ovn.calls.clear()

    r = api.client.post("/floating-ips/fip-free/associate", json={"port": port["id"], "router": "r1"})
    assert r.status_code == 200, r.text
    assert [(sw, d) for sw, d, *_ in api.ovn.creates()] == [("ext-net", "from-lport")]

    api.ovn.calls.clear()
    api.ovn.found = ["row-1"]
    assert api.client.post("/floating-ips/fip-free/disassociate").status_code == 200
    assert api.ovn.removes() and api.ovn.creates() == []


def test_deleting_a_floating_ip_removes_its_rows(api):
    p = policy(api)
    api.client.patch("/floating-ips/fip-1", json={"qos_policy_id": p["id"]})
    api.ovn.calls.clear()
    api.ovn.found = ["row-1"]

    assert api.client.delete("/floating-ips/fip-1").status_code == 200

    assert api.ovn.removes()


def test_a_policy_in_use_by_a_floating_ip_cannot_be_deleted(api):
    p = policy(api)
    api.client.patch("/floating-ips/fip-1", json={"qos_policy_id": p["id"]})

    r = api.client.delete(f"/qos/policies/{p['id']}")

    assert r.status_code == 409 and "floating IP" in r.json()["detail"]


# ── router ──────────────────────────────────────────────────────────────────────

def test_a_router_policy_limits_the_traffic_of_the_gateway_address(api):
    p = policy(api, rules=(("egress", 800), ("ingress", 500)))

    r = api.client.patch("/routers/r1", json={"qos_policy_id": p["id"]})

    assert r.status_code == 200 and r.json()["qos_policy_id"] == p["id"]
    assert api.ovn.finds() == ["external_ids:cloudx_router=r-1"]
    assert [(sw, d, m) for sw, d, m, _ in api.ovn.creates()] == [
        ("ext-net", "from-lport", '"inport == \\"lsp-r1-external\\" && ip4.src == 203.0.113.1"'),
        ("ext-net", "to-lport", '"outport == \\"lsp-r1-external\\" && ip4.dst == 203.0.113.1"'),
    ]


def test_a_router_without_a_gateway_only_stores_the_policy_until_it_gets_one(api):
    p = policy(api)
    api.client.patch("/routers/no-gw", json={"qos_policy_id": p["id"]})
    assert api.ovn.creates() == []

    r = api.client.post("/routers/no-gw/gateway", json={"external_network": "ext-net"})

    assert r.status_code == 200, r.text
    assert [(sw, d) for sw, d, *_ in api.ovn.creates()] == [("ext-net", "from-lport")]


def test_detaching_the_router_policy_removes_its_rows(api):
    p = policy(api)
    api.client.patch("/routers/r1", json={"qos_policy_id": p["id"]})
    api.ovn.calls.clear()
    api.ovn.found = ["row-1"]

    r = api.client.patch("/routers/r1", json={"qos_policy_id": None})

    assert r.status_code == 200 and api.ovn.removes() and api.ovn.creates() == []


def test_updating_only_the_routes_leaves_the_router_policy_alone(api):
    p = policy(api)
    api.client.patch("/routers/r1", json={"qos_policy_id": p["id"]})
    api.ovn.calls.clear()

    api.client.patch("/routers/r1", json={"routes": []})

    assert api.ovn.creates() == [] and api.ovn.removes() == []


def test_deleting_a_router_removes_its_rows(api):
    p = policy(api)
    api.client.patch("/routers/r1", json={"qos_policy_id": p["id"]})
    api.ovn.calls.clear()
    api.ovn.found = ["row-1"]

    api.client.delete("/routers/r1")

    assert api.ovn.removes()


def test_a_policy_in_use_by_a_router_cannot_be_deleted(api):
    p = policy(api)
    api.client.patch("/routers/r1", json={"qos_policy_id": p["id"]})

    assert api.client.delete(f"/qos/policies/{p['id']}").status_code == 409


# ── start of networking-api ─────────────────────────────────────────────────────

def test_start_puts_back_the_rows_of_network_floating_ip_and_router_policies(api):
    p = policy(api)
    new_port(api, name="a")
    api.client.patch("/networks/private-net", json={"qos_policy_id": p["id"]})
    api.client.patch("/floating-ips/fip-1", json={"qos_policy_id": p["id"]})
    api.client.patch("/routers/r1", json={"qos_policy_id": p["id"]})
    api.ovn.calls.clear()

    with api.db.SessionLocal() as db:
        api.qos_ovn.restore_all(db)

    assert sorted(sw for sw, *_ in api.ovn.creates()) == ["ext-net", "ext-net", "private-net"]


def test_only_one_of_the_workers_that_start_together_puts_the_rows_back(api, monkeypatch):
    p = policy(api)
    api.client.patch("/floating-ips/fip-1", json={"qos_policy_id": p["id"]})
    api.ovn.calls.clear()
    monkeypatch.setattr(api.qos_ovn, "_is_first", lambda db: False)  # another worker holds the lock

    with api.db.SessionLocal() as db:
        api.qos_ovn.restore_all(db)

    assert api.ovn.calls == []
