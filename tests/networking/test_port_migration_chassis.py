"""Live migration with OVN multi-chassis: compute-worker binds a server's port to the source and the target chassis
while the guest moves (requested-chassis=src,dst, activation-strategy=rarp) and takes both options away afterwards."""
import pytest

from tests.networking.test_port_qos_policy import api, new_port  # noqa: F401  (fixtures)

TOKEN = {"X-Internal-Token": "t" * 32}


@pytest.fixture
def instance_port(api, monkeypatch):  # noqa: F811
    monkeypatch.setenv("INTERNAL_TOKEN", "t" * 32)
    port = new_port(api, name="web-port")
    with api.db.SessionLocal() as db:
        row = db.get(api.models.Port, port["id"])
        row.device_owner, row.device_id = "compute:instance", "srv-1"
        lsp = row.ovn_name
        db.commit()
    api.ovn.calls.clear()
    return {"id": port["id"], "lsp": lsp}


def test_both_chassis_are_requested_with_rarp_activation(api, instance_port):  # noqa: F811
    r = api.client.put(f"/internal/ports/{instance_port['id']}/migration", json={"chassis": ["comp01", "comp02"]}, headers=TOKEN)

    assert r.status_code == 200, r.text
    assert api.ovn.calls == [["set", "Logical_Switch_Port", instance_port["lsp"],
                              'options:requested-chassis="comp01,comp02"', "options:activation-strategy=rarp"]]


def test_the_options_go_away_and_nothing_else_is_touched(api, instance_port):  # noqa: F811
    r = api.client.delete(f"/internal/ports/{instance_port['id']}/migration", headers=TOKEN)

    assert r.status_code == 200, r.text
    assert api.ovn.calls == [["--if-exists", "remove", "Logical_Switch_Port", instance_port["lsp"], "options", "requested-chassis"],
                             ["--if-exists", "remove", "Logical_Switch_Port", instance_port["lsp"], "options", "activation-strategy"]]
    assert not any("lsp-set-options" in c for c in api.ovn.calls)


@pytest.mark.parametrize("chassis", [[], ["comp01"], ["comp01", "comp01"], ["comp01", "comp02", "comp03"], ["comp01", "bad,name"],
                                     ["comp01", ""], ["comp01", 'x"y']])
def test_anything_but_two_distinct_chassis_names_is_refused(api, instance_port, chassis):  # noqa: F811
    r = api.client.put(f"/internal/ports/{instance_port['id']}/migration", json={"chassis": chassis}, headers=TOKEN)

    assert r.status_code == 422, r.text
    assert api.ovn.calls == []


def test_a_port_that_is_not_a_servers_is_refused(api, monkeypatch):  # noqa: F811
    monkeypatch.setenv("INTERNAL_TOKEN", "t" * 32)
    port = new_port(api, name="router-ish")
    api.ovn.calls.clear()

    r = api.client.put(f"/internal/ports/{port['id']}/migration", json={"chassis": ["comp01", "comp02"]}, headers=TOKEN)

    assert r.status_code == 409
    assert api.ovn.calls == []


def test_users_cannot_call_it(api, instance_port):  # noqa: F811
    r = api.client.put(f"/internal/ports/{instance_port['id']}/migration", json={"chassis": ["comp01", "comp02"]})

    assert r.status_code in (401, 403)
    assert api.ovn.calls == []


def test_an_unknown_port_is_404(api, instance_port):  # noqa: F811
    assert api.client.delete("/internal/ports/nope/migration", headers=TOKEN).status_code == 404
