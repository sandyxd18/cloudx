"""Address pairs and port security off are for the network's own project and admins, as in Neutron: with a pair, OVN answers for
an address on the network, which on a shared or external one may be another project's."""
import pytest

from tests.networking.test_ovn_object_names import ADMIN, ONE, TWO, as_, network, ok, ovn_api

PAIRS = {"allowed_address_pairs": [{"ip_address": "10.0.0.77"}]}


@pytest.fixture
def api(networking, monkeypatch):
    api = ovn_api(networking, monkeypatch)
    api.net = network(api, ONE)
    ok(api.client.post("/rbac-policies", json={"object_type": "network", "object_id": api.net["id"], "action": "access_as_shared", "target_project": "proj-2"}))
    return api


def port(api, who, name="p", **body):
    as_(api, who)
    return api.client.post("/ports", json={"name": name, "network": api.net["id"], **body})


@pytest.mark.parametrize("body", [PAIRS, {"port_security_enabled": False}])
def test_a_guest_project_does_not_get_them_on_a_new_port(api, body):
    assert port(api, TWO, **body).status_code == 403
    assert api.client.get("/ports").json()["items"] == []
    assert port(api, TWO).status_code == 201


def test_a_guest_project_does_not_get_them_on_its_port_later(api):
    p = ok(port(api, TWO))
    assert api.client.put(f"/ports/{p['id']}", json={"name": "renamed", **PAIRS}).status_code == 403
    assert api.client.post(f"/ports/{p['id']}/security/disable").status_code == 403
    after = api.client.get(f"/ports/{p['id']}").json()
    assert (after["name"], after["allowed_address_pairs"], after["port_security_enabled"]) == ("p", [], True)


def test_a_guest_project_may_go_back_to_the_defaults(api, networking):
    p = ok(port(api, TWO))
    with networking.SessionLocal() as db:   # made by an older version
        row = db.get(networking.models.Port, p["id"])
        row.allowed_address_pairs, row.port_security_enabled = '[{"ip_address": "10.0.0.77"}]', False
        db.commit()
    assert ok(api.client.put(f"/ports/{p['id']}", json={"allowed_address_pairs": []}))["allowed_address_pairs"] == []
    assert ok(api.client.post(f"/ports/{p['id']}/security/enable"))["port_security_enabled"] is True


@pytest.mark.parametrize("who", [ONE, ADMIN])
def test_the_networks_project_and_admins_get_them(api, who):
    assert ok(port(api, who, **PAIRS))["allowed_address_pairs"] == PAIRS["allowed_address_pairs"]
    p = ok(port(api, who, "q"))
    assert ok(api.client.put(f"/ports/{p['id']}", json=PAIRS))["allowed_address_pairs"] == PAIRS["allowed_address_pairs"]
    assert ok(api.client.post(f"/ports/{p['id']}/security/disable"))["port_security_enabled"] is False
    assert ok(port(api, who, "r", port_security_enabled=False))["port_security_enabled"] is False
