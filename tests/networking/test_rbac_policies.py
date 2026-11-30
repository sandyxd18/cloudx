"""RBAC policies on networks: who besides the owner may see and use a network."""
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def api(networking, monkeypatch):
    from shared.auth_middleware import require_auth

    who = {"project_id": "proj-1", "role": "member"}
    networking.app.dependency_overrides[require_auth] = lambda: who
    monkeypatch.setattr(networking.ovn_cli, "ovn", lambda *a, **k: "")
    monkeypatch.setattr(networking.events, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    networking.who = who
    networking.client = TestClient(networking.app)
    with networking.db.SessionLocal() as db:
        m = networking.models
        db.add_all([m.Network(id="net-1", name="private-net", project_id="proj-1"),
                    m.Subnet(id="sub-1", name="sub-1", network_id="net-1", cidr="10.0.0.0/24", gateway="10.0.0.1", ip_version=4, project_id="proj-1"),
                    m.Network(id="net-ext", name="ext-net", project_id="proj-1", external=True),
                    m.SecurityGroup(id="sg-default", name="default")])
        db.commit()
    return networking


def as_project(api, project, role="member"):
    api.who.update(project_id=project, role=role)


def grant(api, network="net-1", target="proj-2", action="access_as_shared"):
    return api.client.post("/rbac-policies", json={"object_type": "network", "object_id": network, "action": action, "target_project": target})


def listed(api):
    """Ids of the private-net in the network list (the external network is open to everyone and not what these tests are about)."""
    return [n["id"] for n in api.client.get("/networks").json()["items"] if n["id"] == "net-1"]


def sees(api, network="net-1"):
    return api.client.get(f"/networks/{network}").status_code == 200


# ── making and reading policies ─────────────────────────────────────────────────

def test_the_owner_shares_a_network_with_a_project(api):
    r = grant(api)

    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["object_type"], body["object_id"], body["action"], body["target_project"], body["project_id"]) == (
        "network", "net-1", "access_as_shared", "proj-2", "proj-1")


def test_the_network_can_be_named_instead_of_given_by_id(api):
    assert grant(api, network="private-net").json()["object_id"] == "net-1"


def test_a_policy_for_the_same_target_and_action_twice_is_a_conflict(api):
    assert grant(api).status_code == 201
    assert grant(api).status_code == 409
    assert grant(api, target="proj-3").status_code == 201


@pytest.mark.parametrize("body", [{"object_type": "port"}, {"action": "access_as_owner"}, {"target_project": ""}])
def test_a_policy_with_nonsense_fields_is_refused(api, body):
    full = {"object_type": "network", "object_id": "net-1", "action": "access_as_shared", "target_project": "proj-2", **body}
    assert api.client.post("/rbac-policies", json=full).status_code == 422


def test_a_network_that_does_not_exist_is_a_404(api):
    assert grant(api, network="nope").status_code == 404


def test_another_project_cannot_share_a_network_it_cannot_see(api):
    as_project(api, "proj-2")
    assert grant(api, target="proj-3").status_code == 404


def test_a_project_that_only_sees_a_shared_network_cannot_share_it_further(api):
    assert grant(api).status_code == 201
    as_project(api, "proj-2")
    assert grant(api, target="proj-3").status_code == 403


def test_an_admin_can_share_a_network_of_any_project(api):
    as_project(api, "proj-9", "admin")
    r = grant(api)
    assert r.status_code == 201 and r.json()["project_id"] == "proj-1"   # the owner of the network, not the admin


def test_external_access_needs_an_external_network(api):
    assert grant(api, action="access_as_external").status_code == 400
    assert grant(api, network="net-ext", action="access_as_external").status_code == 201


def test_the_owner_and_the_target_see_the_policy_and_others_do_not(api):
    pid = grant(api).json()["id"]

    assert [p["id"] for p in api.client.get("/rbac-policies").json()["rbac_policies"]] == [pid]
    as_project(api, "proj-2")
    assert [p["id"] for p in api.client.get("/rbac-policies").json()["rbac_policies"]] == [pid]
    assert api.client.get(f"/rbac-policies/{pid}").status_code == 200
    as_project(api, "proj-3")
    assert api.client.get("/rbac-policies").json()["rbac_policies"] == []
    assert api.client.get(f"/rbac-policies/{pid}").status_code == 404


# ── what a policy grants ────────────────────────────────────────────────────────

def test_a_private_network_is_hidden_until_it_is_shared_with_the_project(api):
    as_project(api, "proj-2")
    assert not sees(api)
    assert listed(api) == []

    as_project(api, "proj-1")
    grant(api)

    as_project(api, "proj-2")
    assert sees(api)
    assert listed(api) == ["net-1"]
    as_project(api, "proj-3")
    assert not sees(api)


def test_a_wildcard_policy_shares_with_every_project_and_shows_the_network_as_shared(api):
    grant(api, target="*")
    for project in ("proj-2", "proj-3"):
        as_project(api, project)
        assert sees(api)
    as_project(api, "proj-1")
    assert api.client.get("/networks/net-1").json()["shared"] is True


def test_a_network_shared_with_one_project_is_not_shown_as_shared(api):
    grant(api)
    assert api.client.get("/networks/net-1").json()["shared"] is False


def test_the_target_can_put_a_port_on_the_shared_network(api):
    grant(api)
    as_project(api, "proj-2")

    r = api.client.post("/ports", json={"name": "p2", "network": "net-1"})

    assert r.status_code in (200, 201), r.text


def test_deleting_the_policy_takes_the_access_away(api):
    pid = grant(api).json()["id"]
    assert api.client.delete(f"/rbac-policies/{pid}").status_code == 204
    as_project(api, "proj-2")
    assert not sees(api)


def test_only_the_owner_or_an_admin_deletes_a_policy(api):
    pid = grant(api).json()["id"]
    as_project(api, "proj-2")
    assert api.client.delete(f"/rbac-policies/{pid}").status_code == 403
    as_project(api, "proj-9", "admin")
    assert api.client.delete(f"/rbac-policies/{pid}").status_code == 204


def test_a_policy_cannot_be_removed_while_the_target_has_ports_on_the_network(api):
    pid = grant(api).json()["id"]
    as_project(api, "proj-2")
    port = api.client.post("/ports", json={"name": "p2", "network": "net-1"}).json()
    as_project(api, "proj-1")

    assert api.client.delete(f"/rbac-policies/{pid}").status_code == 409

    as_project(api, "proj-2")
    api.client.delete(f"/ports/{port['id']}")
    as_project(api, "proj-1")
    assert api.client.delete(f"/rbac-policies/{pid}").status_code == 204


def test_ports_of_the_owner_do_not_block_removing_a_policy(api):
    pid = grant(api).json()["id"]
    api.client.post("/ports", json={"name": "mine", "network": "net-1"})
    assert api.client.delete(f"/rbac-policies/{pid}").status_code == 204


def test_removing_the_wildcard_is_blocked_by_a_port_of_any_other_project(api):
    pid = grant(api, target="*").json()["id"]
    as_project(api, "proj-3")
    api.client.post("/ports", json={"name": "p3", "network": "net-1"})
    as_project(api, "proj-1")
    assert api.client.delete(f"/rbac-policies/{pid}").status_code == 409


def test_a_port_does_not_block_removal_when_another_grant_still_covers_it(api):
    wildcard = grant(api, target="*").json()["id"]
    grant(api, target="proj-2")
    as_project(api, "proj-2")
    api.client.post("/ports", json={"name": "p2", "network": "net-1"})
    as_project(api, "proj-1")

    assert api.client.delete(f"/rbac-policies/{wildcard}").status_code == 204   # proj-2 keeps its own entry


def test_changing_the_target_moves_the_access(api):
    pid = grant(api).json()["id"]

    r = api.client.put(f"/rbac-policies/{pid}", json={"target_project": "proj-3"})

    assert r.status_code == 200 and r.json()["target_project"] == "proj-3"
    as_project(api, "proj-2")
    assert not sees(api)
    as_project(api, "proj-3")
    assert sees(api)


def test_changing_the_target_is_blocked_while_the_old_target_has_ports(api):
    pid = grant(api).json()["id"]
    as_project(api, "proj-2")
    api.client.post("/ports", json={"name": "p2", "network": "net-1"})
    as_project(api, "proj-1")
    assert api.client.put(f"/rbac-policies/{pid}", json={"target_project": "proj-3"}).status_code == 409


def test_changing_the_target_to_one_that_already_has_the_entry_is_a_conflict(api):
    pid = grant(api).json()["id"]
    grant(api, target="proj-3")
    assert api.client.put(f"/rbac-policies/{pid}", json={"target_project": "proj-3"}).status_code == 409


def test_deleting_a_network_removes_its_policies(api):
    pid = grant(api).json()["id"]
    assert api.client.delete("/networks/net-1").status_code in (200, 409)  # the subnet blocks it
    with api.db.SessionLocal() as db:
        db.delete(db.get(api.models.Subnet, "sub-1"))
        db.commit()
    assert api.client.delete("/networks/net-1").status_code == 200
    assert api.client.get(f"/rbac-policies/{pid}").status_code == 404


# ── external networks ───────────────────────────────────────────────────────────

def test_an_external_network_with_no_external_policy_is_visible_to_everyone_as_before(api):
    as_project(api, "proj-3")
    assert sees(api, "net-ext")


def test_an_external_policy_narrows_an_external_network_to_its_targets_and_the_owner(api):
    grant(api, network="net-ext", target="proj-2", action="access_as_external")

    as_project(api, "proj-2")
    assert sees(api, "net-ext")
    as_project(api, "proj-3")
    assert not sees(api, "net-ext")
    assert [n["id"] for n in api.client.get("/networks").json()["items"] if n["id"] == "net-ext"] == []
    as_project(api, "proj-1")
    assert sees(api, "net-ext")
    as_project(api, "proj-9", "admin")
    assert sees(api, "net-ext")


def test_a_wildcard_external_policy_keeps_the_network_open(api):
    grant(api, network="net-ext", target="*", action="access_as_external")
    as_project(api, "proj-3")
    assert sees(api, "net-ext")


def test_the_shared_flag_still_works_without_any_policy(api):
    with api.db.SessionLocal() as db:
        db.get(api.models.Network, "net-1").shared = True
        db.commit()
    as_project(api, "proj-7")
    assert sees(api)
