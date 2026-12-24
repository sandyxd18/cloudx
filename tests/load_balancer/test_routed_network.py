"""Load balancers on a routed network: an ALB runs on a node that reaches the segment of its VIP and fails over only to
such a node; an NLB's VIP needs a named subnet."""
from datetime import datetime, timedelta

import pytest
import requests
from tests.networking_peer import make_routed, net_ports


@pytest.fixture
def env(lbs, monkeypatch):
    make_routed(lbs.net, monkeypatch)
    monkeypatch.setattr(lbs.m.peers, "compute_hosts", lambda: [])   # compute-api does not answer: every node with a live lb-worker
    return lbs


def alive(env, *hosts, stale=()):
    with env.m.SessionLocal() as db:
        for h in hosts:
            db.add(env.m.LBAgentHost(host=h, last_seen=datetime.utcnow()))
        for h in stale:
            db.add(env.m.LBAgentHost(host=h, last_seen=datetime.utcnow() - timedelta(hours=1)))
        db.commit()


def create(env, lb_type="ALB", **over):
    return env.client.post("/load-balancers", json={"name": "web", "lb_type": lb_type, "vip_network_id": "p2-net", **over})


def test_an_alb_runs_on_a_node_that_reaches_a_segment_and_its_vip_is_from_there(env):
    alive(env, "node3", "node2")

    r = create(env)

    assert r.status_code == 201, r.text
    assert r.json()["host"] == "node2" and r.json()["vip_address"].startswith("10.9.0.")


def test_an_alb_with_a_named_subnet_runs_on_a_node_of_that_segment(env):
    alive(env, "node1", "node2")

    r = create(env, vip_subnet_id="sub-net-p2-b")

    assert r.status_code == 201, r.text
    assert r.json()["host"] == "node2" and r.json()["vip_address"].startswith("10.9.0.")


def test_an_alb_without_a_node_reaching_the_network_is_refused_before_anything_is_made(env):
    alive(env, "node3")

    r = create(env)

    assert r.status_code == 409 and "reaches" in r.json()["detail"]
    assert net_ports(env.net) == {}


def test_an_nlb_on_a_routed_network_needs_a_subnet(env):
    r = create(env, lb_type="NLB")

    assert r.status_code == 400 and "routed" in r.json()["detail"]
    assert net_ports(env.net) == {}
    r = create(env, lb_type="NLB", vip_subnet_id="sub-net-p2")
    assert r.status_code == 201 and r.json()["vip_address"].startswith("10.3.0.")


def test_an_alb_fails_over_only_to_a_node_of_its_segment(env):
    alive(env, "node1", "node3")
    lb = create(env).json()
    assert lb["host"] == "node1"
    with env.m.SessionLocal() as db:
        db.query(env.m.LBAgentHost).filter_by(host="node1").update({"last_seen": datetime.utcnow() - timedelta(hours=1)})
        db.add(env.m.LBAgentHost(host="node2", last_seen=datetime.utcnow()))
        db.commit()

    env.m.controller.fail_over()

    with env.m.SessionLocal() as db:
        row = db.get(env.m.LoadBalancer, lb["id"])
        assert row.host == "node1" and row.operating_status == "ERROR"   # node2 and node3 are on no segment of its VIP


def test_a_networking_api_without_segment_hosts_counts_as_nothing_routed(env, monkeypatch):
    """During a rolling upgrade networking-api may be older than load-balancer-api: no routed network there either."""
    alive(env, "node3")
    real = env.m.peers.net

    def older(method, path, *a, **kw):
        if path.startswith("/internal/segment-hosts"):
            response = type("R", (), {"status_code": 404, "json": lambda self: {"detail": "Not Found"}})()
            raise requests.HTTPError("404", response=response)
        return real(method, path, *a, **kw)

    monkeypatch.setattr(env.m.peers, "net", older)

    r = env.client.post("/load-balancers", json={"name": "web", "lb_type": "ALB", "vip_network_id": "shared-net"})

    assert r.status_code == 201, r.text
    assert r.json()["host"] == "node3"
