"""Seeing a network (external, or shared by an RBAC entry) is not owning it: only its project and an admin may change it,
delete it or put subnets on it."""
import pytest

from tests.networking.test_ovn_object_names import ADMIN, ONE, TWO, as_, network, ok, ovn_api
from tests.networking.test_router_gateway_address import external


@pytest.fixture
def api(networking, monkeypatch):
    return ovn_api(networking, monkeypatch)


def shared_by_one(api):
    net = network(api, ONE, "mine", "10.7.0.0/24")
    as_(api, ONE)
    ok(api.client.post("/rbac-policies", json={"object_type": "network", "object_id": net["id"], "action": "access_as_shared",
                                               "target_project": "proj-2"}))
    return net


def subnet_on(api, net, cidr="10.66.0.0/24", name="extra"):
    return api.client.post("/subnets", json={"name": name, "network": net["id"], "cidr": cidr, "gateway": cidr.replace(".0/24", ".1"),
                                             "allocation_start": cidr.replace(".0/24", ".5")})


@pytest.mark.parametrize("made", [external, shared_by_one])
def test_a_project_that_only_sees_a_network_cannot_touch_it(api, made):
    net = made(api)
    with api.db.SessionLocal() as db:
        before = {c.name: getattr(db.get(api.models.Network, net["id"]), c.name) for c in api.models.Network.__table__.columns}
    as_(api, TWO)

    assert api.client.get(f"/networks/{net['id']}").status_code == 200   # it does see it
    assert api.client.put(f"/networks/{net['id']}", json={"qos_policy_id": None}).status_code == 403
    assert subnet_on(api, net).status_code == 403
    assert api.client.delete(f"/networks/{net['id']}").status_code == 403

    with api.db.SessionLocal() as db:
        after = {c.name: getattr(db.get(api.models.Network, net["id"]), c.name) for c in api.models.Network.__table__.columns}
    assert after == before


def test_an_external_network_without_subnets_is_not_deleted_by_a_member(api):
    as_(api, ADMIN)
    ext = ok(api.client.post("/networks", json={"name": "public", "external": True}))
    as_(api, TWO)

    assert api.client.delete("/networks/public").status_code == 403
    assert ext["ovn_name"] in api.ovn.switches


@pytest.mark.parametrize("who", [
    {"project_id": "proj-2", "role": "member", "domain_admin": True, "domain_id": "dom-2"},
    {"project_id": None, "role": "admin", "domain_admin": True, "domain_id": "dom-2", "scope_type": "domain"}])
def test_an_admin_of_another_domain_is_no_owner_either(api, monkeypatch, who):
    monkeypatch.setattr("shared.domain.domain_projects", lambda domain_id: ["proj-2"])
    ext = external(api)
    as_(api, who)

    assert api.client.delete(f"/networks/{ext['id']}").status_code == 403
    assert subnet_on(api, ext).status_code == 403


def test_the_owner_and_an_admin_still_may(api):
    net = shared_by_one(api)
    as_(api, ONE)
    assert subnet_on(api, net).status_code == 201
    as_(api, ADMIN)
    assert subnet_on(api, net, "10.67.0.0/24", "extra-2").status_code == 201
    assert api.client.put(f"/networks/{net['id']}", json={"qos_policy_id": None}).status_code == 200


def test_a_project_the_network_is_shared_with_still_uses_it(api):
    net = shared_by_one(api)
    as_(api, TWO)

    assert api.client.post("/ports", json={"name": "guest", "network": net["id"]}).status_code == 201


def test_a_network_nobody_shares_stays_unknown(api):
    net = network(api, ONE, "private", "10.8.0.0/24")
    as_(api, TWO)

    assert subnet_on(api, net).status_code == 404
    assert api.client.delete(f"/networks/{net['id']}").status_code == 404
