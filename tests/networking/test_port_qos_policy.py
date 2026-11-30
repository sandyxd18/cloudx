"""A port's limit and its QoS policy reach OVN: rows on create, update and delete; a policy of another project is not visible."""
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

    def qos(self):
        """The calls that touch QoS rows: ('create', direction) / ('remove', uuid) / ('find',)."""
        out = []
        for c in self.calls:
            if "create" in c and "QoS" in c:
                out.append(("create", next(a for a in c if a.startswith("direction=")).split("=")[1]))
            elif "qos_rules" in c and "remove" in c:
                out.append(("remove", c[-1]))
            elif "find" in c and "QoS" in c:
                out.append(("find",))
        return out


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
        db.add_all([m.Network(id="net-1", name="private-net"),
                    m.Subnet(id="sub-1", name="sub-1", network_id="net-1", cidr="10.0.0.0/24", gateway="10.0.0.1", ip_version=4),
                    m.SecurityGroup(id="sg-default", name="default")])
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


def test_a_port_with_a_limit_gets_an_egress_row_when_it_is_created(api):
    new_port(api, qos_max_kbps=1000, qos_burst_kbps=200)

    assert api.ovn.qos() == [("find",), ("create", "from-lport")]
    create = next(c for c in api.ovn.calls if "create" in c and "QoS" in c)
    assert "bandwidth:rate=1000" in create and "bandwidth:burst=200" in create


def test_a_port_with_no_qos_costs_no_qos_call(api):
    new_port(api)
    assert api.ovn.qos() == []


def test_a_port_created_with_a_policy_gets_the_rows_of_the_policy_and_shows_its_id(api):
    p = policy(api, rules=(("egress", 800), ("ingress", 300)))

    port = new_port(api, qos_policy_id=p["id"])

    assert port["qos_policy_id"] == p["id"]
    assert api.ovn.qos() == [("find",), ("create", "from-lport"), ("create", "to-lport")]


def test_a_policy_can_be_named_instead_of_given_by_id(api):
    p = policy(api, name="by-name")
    assert new_port(api, qos_policy_id="by-name")["qos_policy_id"] == p["id"]


def test_an_unknown_policy_is_a_404_and_no_port_is_made(api):
    r = api.client.post("/ports", json={"name": "p1", "network": "private-net", "qos_policy_id": "nope"})

    assert r.status_code == 404
    assert api.client.get("/ports").json()["items"] == []


def test_a_policy_of_another_project_is_not_visible_to_a_member(api):
    p = policy(api)  # made by proj-1
    api.who.update(project_id="proj-2", role="member")
    with api.db.SessionLocal() as db:
        db.add(api.models.Network(id="net-2", name="n2", project_id="proj-2"))
        db.add(api.models.Subnet(id="sub-2", name="s2", network_id="net-2", cidr="10.1.0.0/24", gateway="10.1.0.1", ip_version=4))
        db.commit()

    r = api.client.post("/ports", json={"name": "p2", "network": "n2", "qos_policy_id": p["id"]})

    assert r.status_code == 404


def test_a_shared_policy_of_another_project_can_be_used(api):
    p = policy(api, shared=True)
    api.who.update(project_id="proj-2", role="member")
    with api.db.SessionLocal() as db:
        db.add(api.models.Network(id="net-2", name="n2", project_id="proj-2"))
        db.add(api.models.Subnet(id="sub-2", name="s2", network_id="net-2", cidr="10.1.0.0/24", gateway="10.1.0.1", ip_version=4))
        db.commit()

    r = api.client.post("/ports", json={"name": "p2", "network": "n2", "qos_policy_id": p["id"]})

    assert r.status_code in (200, 201), r.text


def test_attaching_a_policy_replaces_the_rows_the_port_had(api):
    port = new_port(api, qos_max_kbps=1000)
    p = policy(api, rules=(("ingress", 300),))
    api.ovn.found = ["old-row"]

    r = api.client.patch(f"/ports/{port['id']}", json={"qos_policy_id": p["id"]})

    assert r.status_code == 200 and r.json()["qos_policy_id"] == p["id"]
    assert api.ovn.qos() == [("find",), ("remove", "old-row"), ("create", "from-lport"), ("create", "to-lport")]


def test_detaching_the_policy_with_null_removes_its_rows(api):
    p = policy(api)
    port = new_port(api, qos_policy_id=p["id"])
    api.ovn.calls.clear()
    api.ovn.found = ["row-1"]

    r = api.client.patch(f"/ports/{port['id']}", json={"qos_policy_id": None})

    assert r.json()["qos_policy_id"] is None
    assert api.ovn.qos() == [("find",), ("remove", "row-1")]


def test_changing_the_limit_of_a_port_applies_it(api):
    port = new_port(api)

    api.client.patch(f"/ports/{port['id']}", json={"qos_max_kbps": 50000})

    assert api.ovn.qos() == [("find",), ("create", "from-lport")]


def test_an_update_that_leaves_qos_alone_makes_no_qos_call(api):
    p = policy(api)
    port = new_port(api, qos_policy_id=p["id"])
    api.ovn.calls.clear()

    api.client.patch(f"/ports/{port['id']}", json={"name": "renamed"})

    assert api.ovn.qos() == []


def test_deleting_a_port_removes_its_rows_before_the_port(api):
    p = policy(api)
    port = new_port(api, qos_policy_id=p["id"])
    api.ovn.calls.clear()
    api.ovn.found = ["row-1"]

    assert api.client.delete(f"/ports/{port['id']}").status_code == 200

    order = [("remove" if "qos_rules" in c else "lsp-del") for c in api.ovn.calls if "qos_rules" in c or "lsp-del" in c]
    assert order == ["remove", "lsp-del"]


def test_deleting_a_port_without_qos_makes_no_qos_call(api):
    port = new_port(api)
    api.ovn.calls.clear()
    api.client.delete(f"/ports/{port['id']}")
    assert api.ovn.qos() == []


def test_the_internal_delete_of_a_port_also_removes_its_rows(api, monkeypatch):
    monkeypatch.setenv("INTERNAL_TOKEN", "t" * 32)
    port = new_port(api, qos_max_kbps=1000)
    api.ovn.calls.clear()
    api.ovn.found = ["row-1"]

    r = api.client.delete(f"/internal/ports/{port['id']}", headers={"X-Internal-Token": "t" * 32})

    assert r.status_code == 200 and ("remove", "row-1") in api.ovn.qos()


def test_when_ovn_refuses_the_rows_the_update_fails_and_the_limit_is_not_stored(api):
    port = new_port(api)
    api.ovn.fail_on = "QoS"

    r = api.client.patch(f"/ports/{port['id']}", json={"qos_max_kbps": 9000})

    assert r.status_code == 502
    api.ovn.fail_on = None
    assert api.client.get(f"/ports/{port['id']}").json()["qos_policy"] is None


def test_when_ovn_refuses_the_rows_a_new_port_is_not_stored(api):
    api.ovn.fail_on = "QoS"

    r = api.client.post("/ports", json={"name": "p9", "network": "private-net", "qos_max_kbps": 9000})

    assert r.status_code == 502
    assert api.client.get("/ports").json()["items"] == []


# ── rules and policies that ports use ───────────────────────────────────────────

def test_adding_a_rule_to_a_policy_applies_it_to_every_port_that_uses_it(api):
    p = policy(api, rules=())
    new_port(api, name="a", qos_policy_id=p["id"])
    new_port(api, name="b", qos_policy_id=p["id"])
    api.ovn.calls.clear()

    r = api.client.post(f"/qos/policies/{p['id']}/bandwidth_limit_rules", json={"max_kbps": 700, "direction": "egress"})

    assert r.status_code == 201
    assert api.ovn.qos().count(("create", "from-lport")) == 2


def test_deleting_a_rule_removes_the_rows_of_its_ports(api):
    p = policy(api, rules=(("egress", 800),))
    new_port(api, qos_policy_id=p["id"])
    rule_id = api.client.get(f"/qos/policies/{p['id']}").json()["rules"][0]["id"]
    api.ovn.calls.clear()
    api.ovn.found = ["row-1"]

    r = api.client.delete(f"/qos/policies/{p['id']}/bandwidth_limit_rules/{rule_id}")

    assert r.status_code == 204
    assert api.ovn.qos() == [("find",), ("remove", "row-1")]


def test_a_rule_on_a_policy_nobody_uses_makes_no_ovn_call(api):
    p = policy(api, rules=())
    api.client.post(f"/qos/policies/{p['id']}/bandwidth_limit_rules", json={"max_kbps": 700})
    assert api.ovn.qos() == []


def test_a_policy_in_use_cannot_be_deleted(api):
    p = policy(api)
    new_port(api, qos_policy_id=p["id"])

    r = api.client.delete(f"/qos/policies/{p['id']}")

    assert r.status_code == 409
    assert api.client.get(f"/qos/policies/{p['id']}").status_code == 200


def test_a_policy_nobody_uses_is_deleted_with_its_rules(api):
    p = policy(api)
    assert api.client.delete(f"/qos/policies/{p['id']}").status_code == 204
    assert api.client.get(f"/qos/policies/{p['id']}").status_code == 404


@pytest.mark.parametrize("body", [{"max_kbps": 0}, {"max_kbps": -5}, {"max_kbps": 10, "max_burst_kbps": -1}, {"max_kbps": 10, "direction": "sideways"}])
def test_a_bandwidth_rule_with_nonsense_values_is_refused(api, body):
    p = policy(api, rules=())
    assert api.client.post(f"/qos/policies/{p['id']}/bandwidth_limit_rules", json=body).status_code == 422


def test_a_dscp_rule_is_listed_in_the_policy_and_marks_the_egress_of_its_ports(api):
    p = policy(api, rules=())
    new_port(api, qos_policy_id=p["id"])
    api.ovn.calls.clear()

    r = api.client.post(f"/qos/policies/{p['id']}/dscp_marking_rules", json={"dscp_mark": 46})

    assert r.status_code == 201 and r.json()["dscp_mark"] == 46
    create = next(c for c in api.ovn.calls if "create" in c and "QoS" in c)
    assert "action:dscp=46" in create and "direction=from-lport" in create
    rules = api.client.get(f"/qos/policies/{p['id']}").json()["rules"]
    assert [(x["type"], x["dscp_mark"]) for x in rules] == [("dscp_marking", 46)]


def test_a_second_dscp_rule_in_one_policy_is_a_conflict(api):
    p = policy(api, rules=())
    assert api.client.post(f"/qos/policies/{p['id']}/dscp_marking_rules", json={"dscp_mark": 10}).status_code == 201
    assert api.client.post(f"/qos/policies/{p['id']}/dscp_marking_rules", json={"dscp_mark": 12}).status_code == 409


@pytest.mark.parametrize("mark", [-1, 1, 7, 57, 64])
def test_a_dscp_value_neutron_does_not_accept_is_refused(api, mark):
    p = policy(api, rules=())
    assert api.client.post(f"/qos/policies/{p['id']}/dscp_marking_rules", json={"dscp_mark": mark}).status_code == 422


def test_deleting_the_dscp_rule_removes_the_marking(api):
    p = policy(api, rules=())
    rule = api.client.post(f"/qos/policies/{p['id']}/dscp_marking_rules", json={"dscp_mark": 46}).json()
    new_port(api, qos_policy_id=p["id"])
    api.ovn.calls.clear()
    api.ovn.found = ["row-1"]

    assert api.client.delete(f"/qos/policies/{p['id']}/dscp_marking_rules/{rule['id']}").status_code == 204

    assert api.ovn.qos() == [("find",), ("remove", "row-1")]
    assert api.client.delete(f"/qos/policies/{p['id']}/dscp_marking_rules/{rule['id']}").status_code == 404


# ── start of networking-api ─────────────────────────────────────────────────────

def test_start_puts_back_the_rows_of_every_port_with_qos_and_skips_the_others(api):
    p = policy(api, rules=(("egress", 800),))
    new_port(api, name="with-policy", qos_policy_id=p["id"])
    new_port(api, name="with-limit", qos_max_kbps=100)
    new_port(api, name="plain")
    api.ovn.calls.clear()

    with api.db.SessionLocal() as db:
        api.qos_ovn.restore_all(db)

    assert api.ovn.qos().count(("create", "from-lport")) == 2


def test_start_goes_on_when_one_port_cannot_be_restored(api):
    new_port(api, name="a", qos_max_kbps=100)
    new_port(api, name="b", qos_max_kbps=200)
    api.ovn.calls.clear()
    api.ovn.fail_on = "QoS"

    with api.db.SessionLocal() as db:
        api.qos_ovn.restore_all(db)  # must not raise

    assert len([c for c in api.ovn.calls if "find" in c]) == 2
