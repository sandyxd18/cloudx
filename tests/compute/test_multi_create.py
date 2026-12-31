"""POST /servers with min_count/max_count: name-1..name-N, one reservation id, a launch index each. Nothing goes to a
compute worker before at least min_count servers are ready; with fewer, whatever was made for them is removed."""
import importlib

import pytest
import requests
from fastapi import HTTPException
from tests.compute import test_server_group_ownership as base
from tests.compute.test_server_group_ownership import OTHER, OWNER, Reply

env = base.env


@pytest.fixture
def cloud(env, monkeypatch):
    """A cloud with room for `hosts` servers on its nodes and `quota` servers in the project; it records what is made and
    what is removed."""
    svc = env.svc
    c = type("Cloud", (), {"hosts": 99, "quota": 99, "ports": {}, "volumes": {}, "claims": set(), "casts": [],
                           "fail_port": None, "fail_cast": None})()
    c.ports, c.volumes, c.claims, c.casts, c.calls = {}, {}, set(), [], 0
    monkeypatch.setenv("IMAGE_API_URL", "http://image.test")
    servers = importlib.import_module("services.compute.app.routers.servers")

    def claim(url, headers=None, json=None, timeout=None, **kw):
        if len(c.claims) >= c.hosts:
            full = Reply(409, {"detail": "no provider has room"})
            full.text = ""
            return full
        c.claims.add(json["consumer_uuid"])
        return Reply(200, {"host": "node-1"})

    def release(url, headers=None, timeout=None, **kw):
        c.claims.discard(url.rsplit("/", 1)[1])
        return Reply(200, {})

    def quota(db, project_id, vcpus, ram_mb, count=1):
        used = db.query(svc.Server).filter(svc.Server.project_id == project_id, svc.Server.status != "DELETED").count()
        if used + count > c.quota:
            raise HTTPException(status_code=413, detail="Quota exceeded: max_instances reached")

    def get(url, caller=None):
        if "/images/" in url:
            return {"id": "img1", "name": "cirros"}
        return {"id": "net1", "name": "private-net", "items": []}

    def post(url, payload, caller=None):
        c.calls += 1
        if c.fail_port == c.calls:
            raise HTTPException(status_code=502, detail="networking is down")
        port = {"id": f"port{c.calls}", "name": payload["name"], "mac_address": f"02:00:00:00:00:{c.calls:02x}",
                "fixed_ip": f"10.10.0.{c.calls}"}
        c.ports[port["id"]] = port
        return port

    def block_post(path, payload):
        volume = {"id": f"vol-{payload['name']}", "name": payload["name"], "status": "creating", "size_gb": 8}
        c.volumes[volume["id"]] = volume
        return volume

    def cast(method, payload):
        if c.fail_cast == payload["name"]:
            raise RuntimeError("rabbit is down")
        c.casts.append((method, payload))

    monkeypatch.setattr(requests, "post", claim)
    monkeypatch.setattr(requests, "delete", release)
    monkeypatch.setattr(servers, "_check_project_quota", quota)
    monkeypatch.setattr(svc.clients, "api_get", get)
    monkeypatch.setattr(svc.clients, "api_post", post)
    monkeypatch.setattr(svc.clients, "api_delete", lambda url, payload=None: c.ports.pop(url.rsplit("/", 1)[1].split("?")[0], None))
    monkeypatch.setattr(svc.clients, "block_post", block_post)
    monkeypatch.setattr(svc.clients, "block_delete", lambda path: c.volumes.pop(path.rsplit("/", 1)[1], None))
    monkeypatch.setattr(svc.clients, "cast_to_worker", cast)

    def create(who=OWNER, name="web", **extra):
        env.as_(who)
        return env.client.post("/servers", json={"name": name, "flavor": "small", "network": "net1", "image": "cirros", **extra})

    def rows():
        with svc.SessionLocal() as db:
            return {s.name: s.status for s in db.query(svc.Server).all()}

    c.create, c.rows, c.client, c.svc_clients = create, rows, env.client, svc.clients
    return c


def assert_nothing_left(cloud):
    assert (cloud.rows(), cloud.ports, cloud.volumes, cloud.claims, cloud.casts) == ({}, {}, {}, set(), [])


def test_one_server_is_answered_as_before_with_launch_index_0(cloud):
    r = cloud.create()

    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["name"], body["launch_index"]) == ("web", 0)
    assert body["reservation_id"].startswith("r-") and len(body["reservation_id"]) == 10


def test_three_servers_get_numbered_names_one_reservation_and_a_launch_index_each(cloud):
    r = cloud.create(min_count=3, max_count=3)

    assert r.status_code == 201, r.text
    body = r.json()
    assert set(body) == {"reservation_id", "servers"}
    assert [(s["name"], s["launch_index"], s["hostname"]) for s in body["servers"]] == [
        ("web-1", 0, "web-1"), ("web-2", 1, "web-2"), ("web-3", 2, "web-3")]
    assert {s["reservation_id"] for s in body["servers"]} == {body["reservation_id"]}
    assert len({s["port_id"] for s in body["servers"]}) == len({s["root_volume_id"] for s in body["servers"]}) == 3
    assert [(m, p["name"], p["launch_index"], p["root_volume"]["id"]) for m, p in cloud.casts] == [
        ("build_instance", s["name"], s["launch_index"], s["root_volume_id"]) for s in body["servers"]]


def test_every_server_has_its_create_action(cloud):
    for s in cloud.create(min_count=2).json()["servers"]:
        actions = cloud.client.get(f"/servers/{s['id']}/os-instance-actions").json()["instanceActions"]
        assert [a["action"] for a in actions] == ["create"]


def test_min_count_alone_is_also_the_maximum(cloud):
    assert [s["name"] for s in cloud.create(min_count=2).json()["servers"]] == ["web-1", "web-2"]


@pytest.mark.parametrize("limit", ["hosts", "quota"])
def test_as_many_as_fit_are_made_when_that_is_at_least_min_count(cloud, limit):
    setattr(cloud, limit, 2)

    r = cloud.create(min_count=1, max_count=5)

    assert r.status_code == 201, r.text
    assert [s["name"] for s in r.json()["servers"]] == ["web-1", "web-2"]
    assert cloud.rows() == {"web-1": "BUILD", "web-2": "BUILD"}
    assert (len(cloud.ports), len(cloud.volumes), len(cloud.claims), len(cloud.casts)) == (2, 2, 2, 2)


def test_a_list_of_one_is_still_a_list(cloud):
    cloud.hosts = 1

    assert [s["name"] for s in cloud.create(min_count=1, max_count=2).json()["servers"]] == ["web-1"]


@pytest.mark.parametrize("limit,status", [("hosts", 409), ("quota", 413)])
def test_fewer_than_min_count_leaves_nothing_behind(cloud, limit, status):
    setattr(cloud, limit, 2)

    r = cloud.create(min_count=3, max_count=5)

    assert r.status_code == status, r.text
    assert_nothing_left(cloud)


def test_another_failure_undoes_everything_even_past_min_count(cloud):
    cloud.fail_port = 3

    r = cloud.create(min_count=1, max_count=4)

    assert r.status_code == 502 and r.json()["detail"] == "networking is down"
    assert_nothing_left(cloud)


def test_a_message_that_cannot_be_sent_puts_that_server_alone_in_error(cloud):
    cloud.fail_cast = "web-2"

    r = cloud.create(min_count=3)

    assert r.status_code == 201, r.text
    assert cloud.rows() == {"web-1": "BUILD", "web-2": "ERROR", "web-3": "BUILD"}
    assert [p["name"] for _, p in cloud.casts] == ["web-1", "web-3"]
    assert len(cloud.ports) == len(cloud.volumes) == len(cloud.claims) == 2


def test_one_taken_name_refuses_the_request_before_anything_is_made(cloud):
    cloud.create(name="web-2")
    before = (cloud.rows(), dict(cloud.ports), set(cloud.claims))

    r = cloud.create(min_count=1, max_count=3)

    assert r.status_code == 409 and r.json()["detail"] == "server 'web-2' already exists"
    assert (cloud.rows(), cloud.ports, cloud.claims) == before


def test_a_name_taken_in_another_project_does_not_matter(cloud):
    cloud.create(OTHER, name="web-2")

    assert cloud.create(min_count=3).status_code == 201


def test_several_servers_cannot_share_one_boot_volume(cloud):
    r = cloud.create(image=None, boot_volume="vol1", min_count=2)

    assert r.status_code == 400 and "boot volume" in r.json()["detail"]
    assert_nothing_left(cloud)


@pytest.mark.parametrize("counts", [{"min_count": 0}, {"min_count": 3, "max_count": 2}, {"max_count": 21}, {"min_count": 21},
                                    {"max_count": 0}])
def test_counts_out_of_range_are_refused(cloud, counts):
    assert cloud.create(**counts).status_code == 422
    assert_nothing_left(cloud)


def test_the_list_can_be_narrowed_to_one_reservation(cloud):
    cloud.create(name="other")
    reservation = cloud.create(min_count=2).json()["reservation_id"]

    items = cloud.client.get("/servers", params={"reservation_id": reservation}).json()["items"]

    assert [s["name"] for s in items] == ["web-1", "web-2"]


def test_the_reservation_filter_shows_nothing_of_another_project(cloud, env):
    reservation = cloud.create(min_count=2).json()["reservation_id"]
    env.as_(OTHER)

    assert cloud.client.get("/servers", params={"reservation_id": reservation}).json()["items"] == []


def test_the_metadata_of_a_server_has_its_index_and_reservation(cloud):
    made = cloud.create(min_count=2).json()

    meta = cloud.client.get(f"/servers/{made['servers'][1]['id']}/metadata").json()

    assert (meta["launch_index"], meta["reservation_id"]) == (1, made["reservation_id"])


@pytest.mark.parametrize("count", [1, 3])
def test_the_domain_quota_lock_is_not_held_while_block_store_and_networking_are_asked(cloud, env, monkeypatch, count):
    """The lock lives until the transaction ends, and both services take the same one for the root volume and the port: a
    domain with a cap on instances and one on volumes would wait for itself."""
    from sqlalchemy import event

    svc, held = env.svc, []
    servers = importlib.import_module("services.compute.app.routers.servers")
    monkeypatch.setattr(servers, "_check_project_quota", lambda *a, **k: held.append(1))
    for name in ("after_commit", "after_rollback"):
        event.listen(svc.SessionLocal, name, lambda session: held.clear())
    asked = []
    for name in ("block_post", "api_post"):
        real = getattr(svc.clients, name)
        monkeypatch.setattr(svc.clients, name, lambda *a, real=real, **k: asked.append(bool(held)) or real(*a, **k))

    assert cloud.create(min_count=count).status_code == 201
    assert asked == [False] * (2 * count)


@pytest.mark.parametrize("domain, names", [("example.com", ["my-web-1", "my-web-2"]), (None, [None, None])])
def test_the_ports_get_the_servers_name_when_the_network_has_a_dns_domain(cloud, monkeypatch, domain, names):
    post, get, seen = cloud.svc_clients.api_post, cloud.svc_clients.api_get, []
    monkeypatch.setattr(cloud.svc_clients, "api_post", lambda url, payload, caller=None: seen.append(payload.get("dns_name")) or post(url, payload, caller=caller))
    monkeypatch.setattr(cloud.svc_clients, "api_get", lambda url, caller=None: {**get(url, caller=caller), "dns_domain": domain})

    assert cloud.create(name="My Web", min_count=2).status_code == 201

    assert seen == names
