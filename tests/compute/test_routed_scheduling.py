"""Routed provider networks: a server is only placed or moved where its network segments reach."""
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException
from tests.stack import fresh_service

from tests.compute import test_live_migrate

api, wired = test_live_migrate.api, test_live_migrate.wired
USER = {"project_id": "proj-1", "role": "admin"}


@pytest.fixture
def compute(monkeypatch, tmp_path):
    monkeypatch.setenv("NETWORKING_API_URL", "http://networking.test:1")
    svc = fresh_service("compute", monkeypatch, tmp_path)
    monkeypatch.setattr(svc.service, "compute_hosts", lambda: ["comp01", "comp02.lab"])
    return svc


def answer(svc, monkeypatch, reply):
    asked = []

    def api_get(url, **kwargs):
        asked.append(url)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(svc.clients, "api_get", api_get)
    return asked


def test_the_chassis_names_are_matched_to_compute_hosts(compute, monkeypatch):
    asked = answer(compute, monkeypatch, {"hosts": ["comp01.example", "comp02", "comp09"]})

    assert compute.service.segment_hosts(network_ids=["n1", "n2"], port_ids=["p1"]) == {"comp01", "comp02.lab"}
    url = urlsplit(asked[0])
    assert url.path == "/internal/segment-hosts" and parse_qs(url.query) == {"network": ["n1", "n2"], "port": ["p1"]}


@pytest.mark.parametrize("reply", [{"hosts": None}, {}, HTTPException(status_code=404, detail="Not Found")])
def test_nothing_routed_or_an_older_networking_api_restricts_nothing(compute, monkeypatch, reply):
    answer(compute, monkeypatch, reply)
    assert compute.service.segment_hosts(network_ids=["n1"]) is None


@pytest.mark.parametrize("status", [502, 503, 500])
def test_no_answer_is_503_not_a_guess(compute, monkeypatch, status):
    answer(compute, monkeypatch, HTTPException(status_code=status, detail="down"))
    with pytest.raises(HTTPException) as e:
        compute.service.segment_hosts(network_ids=["n1"])
    assert e.value.status_code == 503


def test_reach_is_one_more_filter(compute):
    svc = compute
    flavor = svc.Flavor(name="f", vcpus=1, ram_mb=1, disk_gb=1, extra_specs=json.dumps({}))
    with svc.SessionLocal() as db:
        assert svc._constraints(db, flavor, reach={"b", "a"})[1] == ["a", "b"]
        assert svc._constraints(db, flavor, host="a", reach={"a", "b"})[1] == ["a"]
        assert svc._constraints(db, flavor, avoid=("a",), reach={"a", "b"}) == (["a"], ["b"])
        for kwargs in ({"reach": set()}, {"host": "c", "reach": {"a"}}):
            with pytest.raises(HTTPException) as e:
                svc._constraints(db, flavor, **kwargs)
            assert e.value.status_code == 409


# ── create ───────────────────────────────────────────────────────────────────

@pytest.fixture
def creating(compute, monkeypatch):
    svc = compute
    for key in ("IMAGE_API_URL", "BLOCK_STORE_API_URL"):
        monkeypatch.setenv(key, "http://peer.test:1")
    svc.bootstrap_flavors()
    seen = {"asked": [], "ports": [], "claims": [], "volumes": [], "events": [], "reach": ["comp02"]}

    def api_get(url, **kwargs):
        if "/internal/segment-hosts" in url:
            seen["asked"].append(parse_qs(urlsplit(url).query))
            seen["events"].append("hosts")
            return {"hosts": seen["reach"]}
        if "/images/" in url:
            return {"id": "image-id", "name": "cirros"}
        name = url.rsplit("/", 1)[-1]
        return {"id": f"id-{name}", "name": name}

    def api_post(url, payload, caller=None):
        seen["ports"].append(payload)
        return {"id": f"port-{len(seen['ports'])}", "name": payload["name"], "mac_address": "02:00:00:00:00:01", "fixed_ip": "10.1.0.5"}

    def claim(db, server_id, project_id, flavor, **kwargs):
        seen["events"].append("claim")
        seen["claims"].append(kwargs)
        svc._constraints(db, flavor, reach=kwargs.get("reach"))   # the real filter: nothing reachable is a 409
        return "comp02.lab"

    def block_post(path, payload):
        seen["volumes"].append(path)
        return {"id": "root-1", "name": "r", "path": "/p", "bootable": True, "status": "available"}

    monkeypatch.setattr(svc.clients, "api_get", api_get)
    monkeypatch.setattr(svc.clients, "api_post", api_post)
    monkeypatch.setattr(svc.clients, "block_post", block_post)
    monkeypatch.setattr(svc.clients, "block_delete", lambda path: None)
    monkeypatch.setattr(svc.clients, "api_delete", lambda url, payload=None: None)
    monkeypatch.setattr(svc.clients, "cast_to_worker", lambda method, payload: None)
    monkeypatch.setattr(svc.servers, "claim_host", claim)

    def create(**extra):
        with svc.SessionLocal() as db:
            return svc.create_server(svc.ServerIn(name="vm1", image="cirros", flavor="tiny", network="front", **extra), USER, db)

    return svc, seen, create


def test_create_asks_about_every_network_before_claiming_and_names_the_host_on_each_port(creating):
    svc, seen, create = creating

    create(networks=["back"])

    assert seen["asked"] == [{"network": ["id-front", "id-back"]}]
    assert seen["events"][:2] == ["hosts", "claim"]
    assert seen["claims"][0]["reach"] == {"comp02.lab"}
    assert [p["host"] for p in seen["ports"]] == ["comp02.lab", "comp02.lab"]


def test_create_with_no_reachable_node_makes_nothing(creating):
    svc, seen, create = creating
    seen["reach"] = []

    with pytest.raises(HTTPException) as e:
        create()

    assert e.value.status_code == 409
    assert seen["ports"] == [] and seen["volumes"] == []


# ── moves and attaching a port ───────────────────────────────────────────────

@pytest.fixture
def moving(wired, monkeypatch):
    svc, client, state, ops = wired
    state["reach"], state["asked"] = ["node-2"], []

    def api_get(url, **kwargs):
        if "/internal/segment-hosts" in url:
            state["asked"].append(parse_qs(urlsplit(url).query))
            return {"hosts": state["reach"]}
        return {"id": url.rsplit("/", 1)[-1], "mac_address": "00:11:22:33:44:55"}

    monkeypatch.setattr(svc.clients, "api_get", api_get)
    monkeypatch.setattr(svc.service, "compute_hosts", lambda: ["node-1", "node-2", "node-3"])
    return svc, client, state, ops


@pytest.mark.parametrize("action", ["live-migrate", "migrate"])
def test_a_move_is_filtered_by_all_of_the_servers_ports(moving, action):
    svc, client, state, _ = moving
    test_live_migrate._server(svc, extra_port_ids="port2")

    r = client.post(f"/servers/srv1/{action}", json={})

    assert r.status_code in (200, 202), r.text
    assert state["asked"] == [{"port": ["port1", "port2"]}]
    assert state["claims"][0]["reach"] == {"node-2"}


@pytest.mark.parametrize("action", ["live-migrate", "migrate"])
def test_a_named_target_that_does_not_reach_is_refused_and_nothing_changes(moving, action):
    svc, client, state, _ = moving
    test_live_migrate._server(svc)

    r = client.post(f"/servers/srv1/{action}", json={"host": "node-3"})

    assert r.status_code == 409 and "node-3" in r.text and "segment" in r.text, r.text
    assert state["claims"] == [] and state["casts"] == []
    with svc.SessionLocal() as db:
        server = db.get(svc.Server, "srv1")
        assert (server.host, server.status) == ("node-1", "ACTIVE")


@pytest.mark.parametrize("reach,status", [(["node-2"], 409), (["node-1"], 200), (None, 200)])
def test_a_port_is_attached_only_where_the_servers_host_reaches_it(moving, reach, status, monkeypatch):
    svc, client, state, _ = moving
    monkeypatch.setattr(svc.clients, "api_put", lambda url, body: {"id": "extra", **body})
    state["reach"] = reach
    test_live_migrate._server(svc)

    r = client.post("/servers/srv1/ports", json={"port": "extra"})

    assert r.status_code == status, r.text
    assert state["asked"] == [{"port": ["extra"]}]
    assert [m for m, _ in state["casts"]] == (["attach_port"] if status == 200 else [])
