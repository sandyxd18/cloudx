"""A container on a routed network runs on a node that reaches a segment of it, and its address is from that segment."""
import importlib

import pytest
import requests
from fastapi.testclient import TestClient
from shared.auth_middleware import require_auth, require_internal
from tests.networking_peer import OTHER, make_routed, net_ports, networking_peer

SEGMENT = {"node1": "10.3.0.", "node2": "10.9.0."}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")
    net, seen = networking_peer(monkeypatch, tmp_path)
    make_routed(net, monkeypatch)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'ct.sqlite'}")
    import services.container.app.main as m
    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    m.app.dependency_overrides[require_auth] = lambda: dict(OTHER)
    m.app.dependency_overrides[require_internal] = lambda: None
    client = TestClient(m.app)
    return type("Env", (), {"m": m, "net": net, "client": client})


def online(env, *hosts):
    for h in hosts:
        env.client.post(f"/internal/ct-agent/{h}/report", json={"containers": {}})
        env.client.get(f"/internal/ct-agent/{h}")


def create(env, name="web", **over):
    return env.client.post("/containers", json={"name": name, "image": "nginx:1.27", "network_id": "p2-net", **over})


def test_the_container_goes_to_a_node_that_reaches_a_segment_and_takes_its_address(env):
    online(env, "node3", "node1", "node2")

    made = [create(env, f"web{i}") for i in range(3)]

    assert all(r.status_code == 201 for r in made), [r.text for r in made]
    hosts = [r.json()["host"] for r in made]
    assert set(hosts) == {"node1", "node2"}                     # never node3, and spread over the two
    for r in made:
        assert r.json()["ip"].startswith(SEGMENT[r.json()["host"]])


def test_a_named_subnet_sends_the_container_to_a_node_of_its_segment(env):
    online(env, "node1", "node2")

    r = create(env, subnet_id="sub-net-p2-b")

    assert r.status_code == 201, r.text
    assert r.json()["host"] == "node2" and r.json()["ip"].startswith("10.9.0.")


def test_no_online_node_reaching_the_network_refuses_and_leaves_nothing(env):
    online(env, "node3")

    r = create(env)

    assert r.status_code == 409 and "reaches" in r.json()["detail"]
    assert net_ports(env.net) == {}


def test_a_plain_network_is_placed_as_before(env):
    online(env, "node3")

    r = env.client.post("/containers", json={"name": "web", "image": "nginx:1.27", "network_id": "net-shared"})

    assert r.status_code == 201, r.text
    assert r.json()["host"] == "node3"


def test_without_an_answer_from_networking_nothing_is_made(env, monkeypatch):
    online(env, "node1")
    real = env.m._net

    def no_answer(method, path, *a, **kw):
        if path.startswith("/internal/segment-hosts"):
            raise requests.ConnectionError("down")
        return real(method, path, *a, **kw)

    monkeypatch.setattr(env.m, "_net", no_answer)

    r = create(env)

    assert r.status_code == 503 and net_ports(env.net) == {}


def test_a_networking_api_without_segment_hosts_counts_as_nothing_routed(env, monkeypatch):
    """During a rolling upgrade networking-api may be older than container-api: no routed network there either."""
    online(env, "node3")
    real = env.m._net

    def older(method, path, *a, **kw):
        if path.startswith("/internal/segment-hosts"):
            response = type("R", (), {"status_code": 404, "json": lambda self: {"detail": "Not Found"}})()
            raise requests.HTTPError("404", response=response)
        return real(method, path, *a, **kw)

    monkeypatch.setattr(env.m, "_net", older)

    r = env.client.post("/containers", json={"name": "web", "image": "nginx:1.27", "network_id": "net-shared"})

    assert r.status_code == 201, r.text
