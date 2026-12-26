"""POST /servers with lease_id: the server takes a place of the lease, and only that."""

import pytest
import requests
from fastapi import HTTPException
from tests.compute import test_multi_create, test_shelve
from tests.compute.test_server_group_ownership import Reply, TOKEN

env, cloud, api = test_multi_create.env, test_multi_create.cloud, test_shelve.api
LEASE = {"id": "L1", "name": "weekend", "project_id": "p1", "flavor": "small", "status": "active", "start_at": "2030-01-01T00:00:00"}


@pytest.fixture
def lab(cloud, env, monkeypatch):
    """A lease of `slots` places; `claims` has what placement was asked."""
    cloud.lease, cloud.slots, cloud.asked, cloud.placement = dict(LEASE), 1, [], 200
    monkeypatch.setenv("RESERVATION_API_URL", "http://reservation.test")
    get = env.svc.clients.api_get

    def api_get(url, caller=None):
        if url.startswith("http://reservation.test"):
            assert caller is not None                      # as the user: a lease of another project is not found
            if cloud.lease is None or not url.endswith(("/leases/weekend", "/leases/L1")):
                raise HTTPException(404, "Lease not found")
            return cloud.lease
        return get(url, caller)

    def claim(url, headers=None, json=None, timeout=None, **kw):
        cloud.asked.append(json)
        if cloud.placement != 200:
            return Reply(cloud.placement, {"detail": "no inventory"})
        if len(cloud.claims) >= cloud.slots:
            full = Reply(409, {"detail": "No valid host: the lease has no free place on a node that will do"})
            full.text = ""
            return full
        cloud.claims.add(json["consumer_uuid"])
        return Reply(200, {"host": "node-1"})
    monkeypatch.setattr(env.svc.clients, "api_get", api_get)
    monkeypatch.setattr(requests, "post", claim)
    return cloud


def test_a_server_of_a_lease_takes_a_place_of_the_lease(lab):
    r = lab.create(lease_id="weekend")
    assert r.status_code == 201, r.text
    assert r.json()["lease_id"] == "L1"
    assert (lab.asked[0]["lease_id"], lab.asked[0]["lease_only"]) == ("L1", True)
    r = lab.create(name="second", lease_id="L1")
    assert r.status_code == 409 and "lease has no free place" in r.text
    assert set(lab.rows()) == {"web"} and len(lab.ports) == 1


def test_without_a_lease_nothing_is_said_about_one(lab):
    assert lab.create().json()["lease_id"] is None
    assert "lease_id" not in lab.asked[0]


def test_as_many_servers_as_the_lease_has_places(lab):
    lab.slots = 2
    r = lab.create(lease_id="L1", min_count=1, max_count=5)
    assert r.status_code == 201 and [s["lease_id"] for s in r.json()["servers"]] == ["L1", "L1"]


@pytest.mark.parametrize("change, code, words", [
    ({"flavor": "large"}, 400, "flavor large"),
    ({"status": "pending"}, 409, "starts at 2030-01-01T00:00:00"),
    ({"status": "expired"}, 409, "has ended"),
    ({"project_id": "p2"}, 404, "not found"),
])
def test_a_lease_that_does_not_fit_the_request_is_refused_before_anything_is_made(lab, change, code, words):
    lab.lease.update(change)
    r = lab.create(lease_id="L1")
    assert r.status_code == code and words in r.text, r.text
    test_multi_create.assert_nothing_left(lab)


def test_a_lease_that_the_user_does_not_see(lab):
    lab.lease = None
    r = lab.create(lease_id="L1")
    assert r.status_code == 404
    assert lab.create(lease_id="../x").status_code == 404
    test_multi_create.assert_nothing_left(lab)


def test_a_partial_lease_can_be_used(lab):
    lab.lease["status"] = "partial"
    assert lab.create(lease_id="L1").status_code == 201


def test_without_an_answer_of_placement_no_server_is_made_beside_the_lease(lab):
    lab.placement = 503
    r = lab.create(lease_id="L1")
    assert r.status_code == 503, r.text
    test_multi_create.assert_nothing_left(lab)


def test_unshelve_asks_for_a_place_of_the_lease_first(api, monkeypatch):
    svc, client, _, _ = api
    test_shelve._server(svc, "SHELVED_OFFLOADED")
    with svc.SessionLocal() as db:
        db.get(svc.Server, "srv1").lease_id = "L1"
        db.commit()
    _, ops = test_shelve._wire(svc, monkeypatch, [])
    asked = {}
    monkeypatch.setattr(ops, "claim_host", lambda *a, **k: asked.update(k) or "node-2")
    assert client.post("/servers/srv1/unshelve").status_code in (200, 202)
    assert asked["lease"] == "L1" and not asked.get("lease_only")


def test_the_nodes_that_take_servers_of_a_flavor(env, monkeypatch):
    svc = env.svc
    with svc.SessionLocal() as db:
        db.add(svc.ComputeService(host="n2", disabled=True, forced_down=False))
        db.commit()
    h = {"X-Internal-Token": TOKEN}
    assert env.client.get("/internal/schedulable-hosts", params={"flavor": "small"}).status_code in (401, 403)
    r = env.client.get("/internal/schedulable-hosts", params={"flavor": "small"}, headers=h)
    assert r.json() == {"exclude_hosts": ["n2"], "only_hosts": None}
    assert env.client.get("/internal/schedulable-hosts", params={"flavor": "gone"}, headers=h).json()["exclude_hosts"] == ["n2"]
    with svc.SessionLocal() as db:
        db.query(svc.Flavor).filter_by(name="small").one().extra_specs = '{"aggregate_instance_extra_specs:ssd": "true"}'
        db.commit()
    r = env.client.get("/internal/schedulable-hosts", params={"flavor": "small"}, headers=h)
    assert r.json() == {"exclude_hosts": ["n2"], "only_hosts": []}      # no node has it: an answer, not an error
