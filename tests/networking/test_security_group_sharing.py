"""A security group shared by an RBAC entry: the other project sees it and puts it on its own ports by id; it stays its owner's."""
import pytest

from tests.networking.test_ovn_object_names import ADMIN, ONE, TWO, as_, network, ok, ovn_api

THREE = {"project_id": "proj-3", "role": "member"}


@pytest.fixture
def api(networking, monkeypatch):
    networking_api = ovn_api(networking, monkeypatch)
    as_(networking_api, ONE)
    networking_api.sg = ok(networking_api.client.post("/security-groups", json={"name": "web-in"}))["id"]
    networking_api.rule = ok(networking_api.client.post(f"/security-groups/{networking_api.sg}/rules", json={
        "direction": "ingress", "protocol": "tcp", "port_min": 443, "remote_ip_prefix": "0.0.0.0/0"}))["id"]
    return networking_api


def share(api, target="proj-2", who=ONE):
    as_(api, who)
    return api.client.post("/rbac-policies", json={"object_type": "security_group", "object_id": api.sg, "action": "access_as_shared",
                                                   "target_project": target})


def guest_port(api, who=TWO, name="guest"):
    net = network(api, who, f"{name}-net", "10.2.0.0/24")
    return api.client.post("/ports", json={"name": name, "network": net["id"], "security_group_ids": [api.sg]})


def test_not_shared_it_does_not_exist_for_another_project(api):
    as_(api, TWO)
    assert api.client.get(f"/security-groups/{api.sg}").status_code == 404
    assert guest_port(api).status_code == 404


@pytest.mark.parametrize("target", ["proj-2", "*"])
def test_the_target_sees_the_group_with_its_rules_and_uses_it_by_id(api, target):
    ok(share(api, target))
    as_(api, TWO)

    shown = ok(api.client.get(f"/security-groups/{api.sg}"))
    assert [r["id"] for r in shown["security_group_rules"]] == [api.rule]
    assert ok(api.client.get(f"/security-groups/{api.sg}/rules"))["items"]
    assert api.sg in [g["id"] for g in api.client.get("/security-groups").json()["items"]]
    port = ok(guest_port(api))
    assert [g["id"] if isinstance(g, dict) else g for g in port["security_group_ids"]] == [api.sg]


def test_a_third_project_still_sees_nothing(api):
    ok(share(api))
    as_(api, THREE)
    assert api.client.get(f"/security-groups/{api.sg}").status_code == 404
    assert api.sg not in [g["id"] for g in api.client.get("/security-groups").json()["items"]]


def test_a_name_never_means_another_projects_group(api):
    ok(share(api))
    net = network(api, TWO, "n2", "10.2.0.0/24")
    r = api.client.post("/ports", json={"name": "p", "network": net["id"], "security_group_ids": ["web-in"]})
    assert r.status_code == 404
    assert api.client.get("/security-groups/web-in").status_code == 404
    ok(api.client.post("/security-groups", json={"name": "web-in"}))   # and the name is free


def test_only_the_owner_and_an_admin_change_it(api):
    ok(share(api))
    as_(api, TWO)
    rule = {"direction": "ingress", "protocol": "any", "remote_ip_prefix": "0.0.0.0/0"}
    assert api.client.post(f"/security-groups/{api.sg}/rules", json=rule).status_code == 403
    assert api.client.delete(f"/security-group-rules/{api.rule}").status_code == 403
    assert api.client.post(f"/security-groups/{api.sg}/apply-preset", json={"preset": "all-traffic"}).status_code == 403
    assert api.client.delete(f"/security-groups/{api.sg}").status_code == 403
    assert share(api, "proj-3", TWO).status_code == 403   # nor passes it on
    as_(api, ONE)
    assert [r["id"] for r in api.client.get(f"/security-groups/{api.sg}/rules").json()["items"]] == [api.rule]
    as_(api, ADMIN)
    assert api.client.post(f"/security-groups/{api.sg}/rules", json=rule).status_code == 201


def test_a_rule_of_an_unseen_group_stays_a_404(api):
    as_(api, TWO)
    assert api.client.delete(f"/security-group-rules/{api.rule}").status_code == 404


def test_the_entry_stays_while_the_project_uses_the_group(api):
    entry = ok(share(api))["id"]
    port = ok(guest_port(api))["id"]
    as_(api, ONE)

    r = api.client.delete(f"/rbac-policies/{entry}")
    assert r.status_code == 409 and "proj-2" in r.json()["detail"]
    assert api.client.put(f"/rbac-policies/{entry}", json={"target_project": "proj-3"}).status_code == 409

    as_(api, TWO)
    ok(api.client.post(f"/ports/{port}/security-groups/clear"))
    as_(api, ONE)
    assert api.client.delete(f"/rbac-policies/{entry}").status_code == 204


def test_the_owner_learns_how_many_ports_of_others_use_it_not_which(api):
    ok(share(api))
    guest = ok(guest_port(api, name="secret-name"))
    net = network(api, ONE, "own-net", "10.1.0.0/24")
    ok(api.client.post("/ports", json={"name": "own-port", "network": net["id"], "security_group_ids": [api.sg]}))

    r = api.client.delete(f"/security-groups/{api.sg}")
    assert r.status_code == 409
    assert "own-port" in r.json()["detail"] and "1 port" in r.json()["detail"] and "secret-name" not in r.json()["detail"]
    shown = ok(api.client.get(f"/security-groups/{api.sg}/ovn"))
    assert len(shown["member_ports"]) == 1 and shown["other_projects_ports"] == 1
    assert guest["id"] not in str(shown)
    as_(api, TWO)
    shown = ok(api.client.get(f"/security-groups/{api.sg}/ovn"))
    assert shown["member_ports"] == [f"port-{guest['id']}"] and shown["other_projects_ports"] == 1


def test_deleting_the_group_removes_its_entries(api):
    ok(share(api))
    as_(api, ONE)
    ok(api.client.delete(f"/security-groups/{api.sg}"))
    assert api.client.get("/rbac-policies").json()["rbac_policies"] == []


def test_external_access_is_not_for_a_group(api):
    as_(api, ONE)
    r = api.client.post("/rbac-policies", json={"object_type": "security_group", "object_id": api.sg, "action": "access_as_external",
                                                "target_project": "*"})
    assert r.status_code == 400
