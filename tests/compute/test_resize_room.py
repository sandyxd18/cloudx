"""A resize is held to the quota of the project and to the room on the node, as a create is."""
import pytest
import requests
from tests.compute import test_catalog_failures, test_shelve
from tests.compute.test_server_group_ownership import Reply

api, _server, _status = test_catalog_failures.api, test_catalog_failures._server, test_catalog_failures._status


@pytest.fixture
def cloud(api, monkeypatch):
    """srv1 has 2 vCPU and 1024 MB on node-1. `claims` is what placement was asked for."""
    svc, client, casts, _ = api
    monkeypatch.setenv("PLACEMENT_API_URL", "http://placement.test")
    c = type("Cloud", (), {})()
    c.svc, c.client, c.casts, c.claims, c.answer = svc, client, casts, [], 200
    c.quota = {"max_instances": 2, "max_vcpus": 8, "max_ram_mb": 8192}
    with svc.SessionLocal() as db:
        for name, v, r in (("mid", 2, 1024), ("big", 4, 4096), ("odd", 1, 4096), ("tiny", 1, 256)):
            db.add(svc.Flavor(name=name, vcpus=v, ram_mb=r, disk_gb=1))
        db.commit()
    _server(svc, "ACTIVE", flavor_name="mid", vcpus=2, ram_mb=1024)

    def post(url, json=None, **kw):
        assert url == "http://placement.test/internal/claim"
        c.claims.append((json["resources"]["VCPU"], json["resources"]["MEMORY_MB"]))
        c.last = json
        if c.answer == "down":
            raise requests.ConnectionError("down")
        r = Reply(c.answer, {"host": "node-1"} if c.answer == 200 else {"detail": "No valid host: insufficient resources or filtered out"})
        r.text = ""
        return r
    monkeypatch.setattr(svc.service.requests, "post", post)
    monkeypatch.setattr(svc.service.requests, "get", lambda url, **kw: Reply(200, c.quota))
    c.resize = lambda flavor: client.post("/servers/srv1/resize", json={"flavor": flavor})

    def done(status="VERIFY_RESIZE"):
        with svc.SessionLocal() as db:
            db.get(svc.Server, "srv1").status = status
            db.commit()

    def record():
        with svc.SessionLocal() as db:
            s = db.get(svc.Server, "srv1")
            return s.flavor, s.vcpus, s.ram_mb, s.status
    c.done, c.record = done, record

    def other(status="ACTIVE", vcpus=4, ram_mb=1024):
        with svc.SessionLocal() as db:
            db.add(svc.Server(id="srv2", name="vm2", project_id="p1", image_id="i", flavor="mid", network_id="n", port_id="p2", host="node-1",
                              status=status, vcpus=vcpus, ram_mb=ram_mb))
            db.commit()
    c.other = other
    return c


def test_a_resize_takes_the_room_on_the_node_of_the_server(cloud):
    assert cloud.resize("big").status_code == 200
    assert cloud.claims == [(4, 4096)] and cloud.last["only_hosts"] == ["node-1"] and cloud.last["exclude_hosts"] == []
    cloud.done()
    assert cloud.client.post("/servers/srv1/confirmResize").status_code == 200
    assert cloud.claims[-1] == (4, 4096)


def test_a_node_without_room_refuses_and_the_server_stays_as_it_was(cloud):
    cloud.answer = 409
    r = cloud.resize("big")
    assert r.status_code == 409 and "node-1 has no room" in r.json()["detail"]
    assert cloud.record() == ("small", 2, 1024, "ACTIVE") and cloud.casts == []


@pytest.mark.parametrize("answer", ["down", 503])
def test_without_placement_a_resize_goes_on_as_a_create_does(cloud, answer):
    cloud.answer = answer
    assert cloud.resize("big").status_code == 200 and cloud.casts == ["resize"]


@pytest.mark.parametrize("limits, which", [({"max_vcpus": 7}, "max_vcpus"), ({"max_ram_mb": 5119}, "max_ram_mb")])
def test_a_resize_over_the_quota_is_refused_before_placement_is_asked(cloud, limits, which):
    cloud.other()                                                     # 6 vCPU and 2048 MB in use, 8 and 5120 after it
    cloud.quota.update(limits)
    r = cloud.resize("big")
    assert r.status_code == 413 and which in r.json()["detail"]
    assert cloud.claims == [] and cloud.record() == ("small", 2, 1024, "ACTIVE") and cloud.casts == []


def test_a_resize_up_to_the_quota_counts_the_server_once(cloud):
    cloud.other()
    cloud.quota = {"max_instances": 2, "max_vcpus": 8, "max_ram_mb": 5120}
    assert cloud.resize("big").status_code == 200


def test_a_project_over_its_quota_can_shrink(cloud):
    cloud.quota = {"max_instances": 1, "max_vcpus": 1, "max_ram_mb": 100}
    assert cloud.resize("tiny").status_code == 200
    cloud.done("ACTIVE")


def test_the_quota_of_the_domain_counts_too(cloud):
    cloud.quota["domain"] = {"domain_id": "d", "project_ids": ["p1"], "caps": {"max_vcpus": 3, "max_instances": 0, "max_ram_mb": 9999}}
    r = cloud.resize("big")
    assert r.status_code == 413 and "Domain quota exceeded: max_vcpus" in r.json()["detail"]


def test_the_larger_of_both_sizes_is_kept_until_the_resize_is_confirmed(cloud):
    assert cloud.resize("odd").status_code == 200                     # less vCPU, more memory
    assert cloud.claims == [(2, 4096)]
    cloud.done()
    cloud.client.post("/servers/srv1/confirmResize")
    assert cloud.claims == [(2, 4096), (1, 4096)]


def test_a_confirm_works_without_placement(cloud):
    cloud.resize("odd"), cloud.done()
    cloud.answer = "down"
    assert cloud.client.post("/servers/srv1/confirmResize").status_code == 200
    assert cloud.record()[3] == "ACTIVE"


def test_a_revert_gives_the_difference_back(cloud):
    cloud.resize("big"), cloud.done()
    assert cloud.client.post("/servers/srv1/revertResize").status_code == 200
    assert cloud.claims == [(4, 4096), (2, 1024)]


@pytest.mark.parametrize("status", ["VERIFY_RESIZE", "ERROR"])
def test_a_revert_to_a_larger_size_needs_quota(cloud, status):
    cloud.resize("tiny"), cloud.done(status)
    cloud.other(vcpus=7)
    r = cloud.client.post("/servers/srv1/revertResize")
    assert r.status_code == 413 and cloud.record() == ("tiny", 1, 256, status)


def test_a_confirmed_resize_ends_the_lease_of_the_server(cloud):
    def lease(new=None):
        with cloud.svc.SessionLocal() as db:
            s = db.get(cloud.svc.Server, "srv1")
            if new:
                s.lease_id = new
                db.commit()
            return s.lease_id
    lease("L")
    cloud.resize("big"), cloud.done()
    assert cloud.last["lease_id"] == "L" and lease() == "L"           # a revert takes the place of the lease again
    cloud.client.post("/servers/srv1/confirmResize")
    assert lease() is None


@pytest.mark.parametrize("status", ["MIGRATING", "RESUMING", "SHELVING", "UNSHELVING", "REBUILD", "STARTING"])
def test_a_server_in_between_two_states_counts(cloud, status):
    cloud.other(status=status, vcpus=5)
    assert cloud.resize("big").status_code == 413


def test_unshelve_needs_quota(api, monkeypatch):
    svc, client, _, _ = api
    _server(svc, "SHELVED_OFFLOADED", vcpus=2, ram_mb=1024)
    casts, _ = test_shelve._wire(svc, monkeypatch, [])
    quota = {"max_instances": 0}
    monkeypatch.setattr(svc.service.requests, "get", lambda url, **kw: Reply(200, quota))
    r = client.post("/servers/srv1/unshelve")
    assert r.status_code == 413 and _status(svc) == "SHELVED_OFFLOADED" and casts == []
    quota["max_instances"] = 1
    assert client.post("/servers/srv1/unshelve").status_code in (200, 202)
