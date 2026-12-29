"""Clearing the external gateway of a router, and QoS rules addressed by the name of their policy."""
import pytest
from fastapi.testclient import TestClient


class Ovn:
    def __init__(self):
        self.calls, self.found = [], []

    def __call__(self, *args, **kwargs):
        self.calls.append(list(args))
        if "find" in args and "QoS" in args:
            return "\n\n".join(f"_uuid               : {u}" for u in self.found)
        return ""

    def has(self, *words):
        return any(all(w in c for w in words) for c in self.calls)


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
            m.Network(id="ext-1", name="ext-net", external=True, gateway_ip="203.0.113.1", provider_cidr="203.0.113.0/24"),
            m.Router(id="r-1", name="r1", project_id="proj-1", external_network_id="ext-1"),
            m.Router(id="r-2", name="no-gw", project_id="proj-1"),
        ])
        db.commit()
    return networking


def test_clearing_the_gateway_removes_its_ports_nat_and_route_from_ovn(api):
    r = api.client.delete("/routers/r1/gateway")

    assert r.status_code == 200, r.text
    assert api.ovn.has("lrp-del", "lrp-r1-external")
    assert api.ovn.has("lsp-del", "lsp-r1-external")
    # every snat row of the router goes: ovn-nbctl matches an snat row by its logical ip, never the gateway address
    assert ["--if-exists", "lr-nat-del", "r1", "snat"] in [list(c) for c in api.ovn.calls]
    assert api.ovn.has("lr-route-del", "r1", "0.0.0.0/0")


def test_the_router_has_no_gateway_afterwards(api):
    api.client.delete("/routers/r1/gateway")

    shown = api.client.get("/routers/r1").json()

    assert shown["external_gateway_info"] is None


def test_a_gateway_can_be_set_again_after_it_was_cleared(api):
    api.client.delete("/routers/r1/gateway")

    assert api.client.post("/routers/r1/gateway", json={"external_network": "ext-net"}).status_code == 200


def test_a_router_without_a_gateway_answers_400(api):
    r = api.client.delete("/routers/no-gw/gateway")

    assert r.status_code == 400 and "gateway" in r.json()["detail"]


def test_the_gateway_stays_while_a_floating_ip_uses_the_router(api):
    with api.db.SessionLocal() as db:
        db.add(api.models.FloatingIP(id="fip-1", name="fip-1", floating_ip="203.0.113.10", router_id="r-1", project_id="proj-1"))
        db.commit()
    api.ovn.calls.clear()

    r = api.client.delete("/routers/r1/gateway")

    assert r.status_code == 409 and "floating IP" in r.json()["detail"]
    assert api.ovn.calls == []


def test_the_qos_rows_of_the_router_go_with_the_gateway(api):
    policy = api.client.post("/qos/policies", json={"name": "gold"}).json()
    api.client.post(f"/qos/policies/{policy['id']}/bandwidth_limit_rules", json={"max_kbps": 800, "direction": "egress"})
    api.client.patch("/routers/r1", json={"qos_policy_id": policy["id"]})
    api.ovn.calls.clear()
    api.ovn.found = ["row-1"]

    api.client.delete("/routers/r1/gateway")

    assert api.ovn.has("qos_rules", "remove", "row-1")
    assert api.client.get("/routers/r1").json()["qos_policy_id"] == policy["id"]  # the policy stays for the next gateway


# ── QoS rules by the name of the policy ─────────────────────────────────────────

def test_rules_are_added_and_deleted_with_the_name_of_the_policy(api):
    api.client.post("/qos/policies", json={"name": "gold"})

    bw = api.client.post("/qos/policies/gold/bandwidth_limit_rules", json={"max_kbps": 500, "direction": "egress"})
    dscp = api.client.post("/qos/policies/gold/dscp_marking_rules", json={"dscp_mark": 46})

    assert bw.status_code == 201 and dscp.status_code == 201
    assert api.client.delete(f"/qos/policies/gold/bandwidth_limit_rules/{bw.json()['id']}").status_code == 204
    assert api.client.delete(f"/qos/policies/gold/dscp_marking_rules/{dscp.json()['id']}").status_code == 204
    assert api.client.delete("/qos/policies/gold").status_code == 204


def test_an_unknown_policy_name_is_404_for_a_rule(api):
    assert api.client.post("/qos/policies/nope/bandwidth_limit_rules", json={"max_kbps": 500}).status_code == 404


# ── only the owner changes a policy ─────────────────────────────────────────────

def _shared_policy_of_proj_1(api):
    p = api.client.post("/qos/policies", json={"name": "gold", "shared": True}).json()
    api.who.update(project_id="proj-2", role="member")
    return p


def test_another_project_sees_a_shared_policy_but_cannot_add_a_rule_to_it(api):
    p = _shared_policy_of_proj_1(api)

    assert api.client.get(f"/qos/policies/{p['id']}").status_code == 200
    r = api.client.post(f"/qos/policies/{p['id']}/bandwidth_limit_rules", json={"max_kbps": 1})

    assert r.status_code == 403 and "owner" in r.json()["detail"]


def test_another_project_cannot_delete_a_rule_or_the_shared_policy(api):
    p = api.client.post("/qos/policies", json={"name": "gold", "shared": True}).json()
    rule = api.client.post(f"/qos/policies/{p['id']}/bandwidth_limit_rules", json={"max_kbps": 500}).json()
    api.client.post(f"/qos/policies/{p['id']}/dscp_marking_rules", json={"dscp_mark": 46})
    api.who.update(project_id="proj-2", role="member")

    assert api.client.delete(f"/qos/policies/{p['id']}/bandwidth_limit_rules/{rule['id']}").status_code == 403
    assert api.client.post(f"/qos/policies/{p['id']}/dscp_marking_rules", json={"dscp_mark": 10}).status_code == 403
    assert api.client.delete(f"/qos/policies/{p['id']}").status_code == 403


def test_the_owner_and_an_admin_still_change_the_policy(api):
    p = api.client.post("/qos/policies", json={"name": "gold", "shared": True}).json()
    api.who.update(project_id="proj-9", role="admin")

    assert api.client.post(f"/qos/policies/{p['id']}/bandwidth_limit_rules", json={"max_kbps": 500}).status_code == 201


def test_a_deleted_router_leaves_no_port_on_the_external_network(api):
    assert api.client.delete("/routers/r1").status_code == 200
    assert api.ovn.has("lsp-del", "lsp-r1-external")
