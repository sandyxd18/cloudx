"""Application load balancers: they are there when lb-worker says so, move when it is silent, and go when it stopped them."""
from datetime import datetime, timedelta

import pytest
from tests.networking_peer import net_ports

LONG_AGO = datetime.utcnow() - timedelta(hours=1)


def row(lbs, lb):
    return lbs.ok("GET", f"/load-balancers/{lb['id']}")


def status(lbs, lb):
    r = row(lbs, lb)
    return r["provisioning_status"], r["status_reason"]


def listener(lbs, lb, port=80, protocol="HTTP", **kw):
    return lbs.ok("POST", f"/load-balancers/{lb['id']}/listeners", 201, name=f"l{port}", protocol=protocol, protocol_port=port, **kw)


def group(lbs, lb):
    """What the security group of the address lets in."""
    m = lbs.net.models
    with lbs.net.db.SessionLocal() as db:
        port = db.get(m.Port, lb["vip_port_id"])
        (g,) = db.query(m.SecurityGroup).filter_by(name=f"lb-{port.id}")
        assert g.id in port.security_group_ids and g.project_id == "p2"
        return sorted((r.protocol, r.port_min, r.remote_ip_prefix) for r in db.query(m.SecurityGroupRule).filter_by(security_group_id=g.id))


def test_it_is_active_when_its_node_runs_it(lbs):
    lb = lbs.alb()
    assert (lb["provisioning_status"], lb["host"], lb["managed_security_group"]) == ("PENDING_CREATE", "node1", True)
    (got,) = lbs.works()
    assert got["lb"]["id"] == lb["id"] and status(lbs, lb) == ("ACTIVE", None) and row(lbs, lb)["operating_status"] == "ONLINE"
    listener(lbs, lb)
    assert status(lbs, lb) == ("PENDING_UPDATE", None)
    lbs.works("node2")
    assert status(lbs, lb)[0] == "PENDING_UPDATE"   # that is another node
    lbs.works()
    assert status(lbs, lb) == ("ACTIVE", None)


def test_a_configuration_that_its_node_refuses(lbs):
    lb = lbs.alb()
    lbs.works()
    listener(lbs, lb)
    now = row(lbs, lb)["revision"]
    report = lambda revision, error=None: lbs.agent("node1", "POST", "/report", json={   # noqa: E731
        "applied": {lb["id"]: {"revision": revision, "error": error}}, "running": [lb["id"]]})
    report(now - 1, "old news")
    assert status(lbs, lb)[0] == "PENDING_UPDATE"
    report(now, "haproxy failed: line 9")
    assert status(lbs, lb) == ("ERROR", "node1: haproxy failed: line 9") and lbs.events[-1][0] == "load_balancer.error"
    report(now)
    assert status(lbs, lb) == ("ACTIVE", None)


def test_what_ran_before_and_does_not_start_again(lbs):
    """The node lost its files, and cannot get the key: the controller, which has nothing to do for it, does not call it active."""
    from services.load_balancer.app import apply
    lb = lbs.alb()
    lbs.works()
    now = row(lbs, lb)["revision"]
    report = lambda error=None: lbs.agent("node1", "POST", "/report", json={"applied": {lb["id"]: {"revision": now, "error": error}}, "running": [lb["id"]]})   # noqa: E731
    report("no key")
    assert apply.one(lb["id"]) and status(lbs, lb) == ("ERROR", "node1: no key")
    report()
    assert status(lbs, lb) == ("ACTIVE", None)


def test_a_worker_of_an_older_version_is_taken_at_its_word(lbs):
    lb = lbs.alb()
    lbs.agent("node1")
    assert status(lbs, lb) == ("ACTIVE", None)
    lbs.ok("DELETE", f"/load-balancers/{lb['id']}", 202)
    assert lbs.agent("node1") == {"load_balancers": [], "deleting": [lb["id"]]}
    assert status(lbs, lb)[0] == "PENDING_DELETE"


def test_the_address_opens_the_ports_of_the_listeners(lbs):
    lb = lbs.alb()
    assert group(lbs, lb) == []
    ls = listener(lbs, lb)
    listener(lbs, lb, 443, "TCP", allowed_cidrs=["10.1.0.7/16", "192.0.2.1"])
    assert group(lbs, lb) == [("tcp", "443", "10.1.0.0/16"), ("tcp", "443", "192.0.2.1/32"), ("tcp", "80", "0.0.0.0/0")]
    lbs.ok("DELETE", f"/listeners/{ls['id']}", 204)
    assert group(lbs, lb) == [("tcp", "443", "10.1.0.0/16"), ("tcp", "443", "192.0.2.1/32")]


def test_one_made_before_2_0_keeps_its_groups_until_it_is_asked_to_change(lbs):
    lb = lbs.alb()
    with lbs.m.SessionLocal() as db:
        db.get(lbs.m.LoadBalancer, lb["id"]).managed_security_group = False
        db.commit()
    listener(lbs, lb)
    assert group(lbs, lb) == []
    lbs.ok("PUT", f"/load-balancers/{lb['id']}", managed_security_group=True)
    assert group(lbs, lb) == [("tcp", "80", "0.0.0.0/0")]
    lbs.ok("PUT", f"/load-balancers/{lb['id']}", 422, managed_security_group=False)


def test_networking_that_is_away_is_asked_again(lbs, monkeypatch):
    lb = lbs.alb()
    lbs.works()

    def down(*a, **k):
        raise lbs.m.requests.ConnectionError("down")
    with monkeypatch.context() as mp:
        mp.setattr(lbs.m.peers, "net", down)
        listener(lbs, lb)
    lbs.works()   # haproxy has it, but the address does not let anybody in
    assert status(lbs, lb) == ("ERROR", "networking-api does not answer")
    lbs.m.controller.unfinished()
    assert status(lbs, lb) == ("ACTIVE", None) and group(lbs, lb) == [("tcp", "80", "0.0.0.0/0")]


# ── Nodes ─────────────────────────────────────────────────────────────────────

def test_a_new_one_goes_to_the_node_with_the_fewest(lbs):
    lbs.alive("node1", "node2", "node3")   # compute does not know node3
    assert [lbs.alb(f"a{i}")["host"] for i in range(4)] == ["node1", "node2", "node1", "node2"]


def test_a_node_without_a_live_worker_gets_none(lbs):
    lbs.alive("node1", at=LONG_AGO)
    assert lbs.alb(host="node2")["host"] == "node2"


def test_without_a_node_nothing_is_made(lbs, monkeypatch):
    monkeypatch.setattr(lbs.m.peers, "compute_hosts", lambda: [])
    r = lbs.client.post("/load-balancers", json={"name": "a", "lb_type": "ALB", "vip_network_id": "net-p2"})
    assert r.status_code == 503 and lbs.ok("GET", "/load-balancers") == {"load_balancers": []} and net_ports(lbs.net) == {}


def test_it_moves_when_its_node_is_silent(lbs):
    lbs.alive("node1", "node2")
    lb = lbs.alb()
    lbs.works()
    lbs.alive("node1", at=LONG_AGO)
    lbs.m.controller.fail_over()
    assert (row(lbs, lb)["host"], status(lbs, lb)[0]) == ("node2", "PENDING_UPDATE")
    assert lbs.events[-1][0] == "load_balancer.failover" and (lbs.events[-1][1]["old_host"], lbs.events[-1][1]["new_host"]) == ("node1", "node2")
    lbs.m.controller.unfinished()
    assert lbs.works("node1") == []   # it comes back, and has to stop it
    assert status(lbs, lb)[0] == "PENDING_UPDATE"
    lbs.works("node2")
    assert status(lbs, lb) == ("ACTIVE", None)


def test_only_the_node_that_it_is_on_answers_for_the_address(lbs):
    """When just lb-worker stops, the old node still has the port: both claimed it in turns and nobody could connect."""
    lbs.alive("node1", "node2")
    agent = lambda host: lbs.agent(host, what=f"?reports=true&chassis=ovn-{host}")   # noqa: E731
    agent("node1"), agent("node2")
    lbs.alb()
    lbs.works()
    assert lbs.chassis[-1] == "ovn-node1"
    lbs.alive("node1", at=LONG_AGO)
    lbs.m.controller.fail_over()
    lbs.m.controller.unfinished()
    assert lbs.chassis[-1] == "ovn-node2"


def test_with_no_other_node_it_waits_for_its_own(lbs, monkeypatch):
    lb = lbs.alb()
    lbs.works()
    lbs.alive("node1", at=LONG_AGO)
    lbs.alive("node9")   # alive, but not a compute node
    monkeypatch.setattr(lbs.m.peers, "compute_hosts", lambda: ["node1"])
    lbs.m.controller.fail_over()
    assert (row(lbs, lb)["host"], row(lbs, lb)["operating_status"]) == ("node1", "ERROR")
    lbs.alive("node1")
    lbs.m.controller.fail_over()
    assert row(lbs, lb)["operating_status"] == "ONLINE"


def test_nobody_heard_of_is_no_reason_to_move(lbs):
    lb = lbs.alb()
    lbs.alive("node1", at=LONG_AGO)
    lbs.m.controller.fail_over()
    assert (row(lbs, lb)["host"], row(lbs, lb)["operating_status"]) == ("node1", "OFFLINE")


# ── Delete ────────────────────────────────────────────────────────────────────

def test_a_delete_waits_for_the_node(lbs):
    lb = lbs.alb()
    lbs.works()
    lbs.ok("DELETE", f"/load-balancers/{lb['id']}", 202)
    lbs.ok("DELETE", f"/load-balancers/{lb['id']}", 202)
    lbs.m.controller.unfinished()
    assert status(lbs, lb)[0] == "PENDING_DELETE" and len(net_ports(lbs.net)) == 1
    assert lbs.agent("node1", what="?reports=true") == {"load_balancers": [], "deleting": [lb["id"]]}
    lbs.agent("node1", "POST", "/report", json={"running": [lb["id"]]})   # still stopping
    assert status(lbs, lb)[0] == "PENDING_DELETE"
    lbs.agent("node1", "POST", "/report", json={"running": []})
    lbs.ok("GET", f"/load-balancers/{lb['id']}", 404)
    assert net_ports(lbs.net) == {} and [k for k, _ in lbs.events].count("load_balancer.delete") == 1


@pytest.mark.parametrize("why", ["the node is dead", "it took too long"])
def test_a_delete_does_not_wait_for_ever(lbs, why):
    lb = lbs.alb()
    lbs.works()
    lbs.ok("DELETE", f"/load-balancers/{lb['id']}", 202)
    if why == "the node is dead":
        lbs.alive("node1", at=LONG_AGO)
    else:
        with lbs.m.SessionLocal() as db:
            db.get(lbs.m.LoadBalancer, lb["id"]).delete_requested_at = LONG_AGO
            db.commit()
    lbs.m.controller.unfinished()
    lbs.ok("GET", f"/load-balancers/{lb['id']}", 404)


def test_one_whose_request_died_says_so_and_can_be_deleted(lbs):
    with lbs.m.SessionLocal() as db:
        db.add(lbs.m.LoadBalancer(id="x", name="x", project_id="p2", lb_type="ALB", host="node1"))
        db.commit()
    lbs.ok("DELETE", "/load-balancers/x", 409)
    lbs.m.controller.unfinished()
    assert status(lbs, {"id": "x"})[0] == "PENDING_CREATE"
    with lbs.m.SessionLocal() as db:
        db.get(lbs.m.LoadBalancer, "x").created_at = LONG_AGO
        db.commit()
    lbs.m.controller.unfinished()
    assert status(lbs, {"id": "x"})[0] == "ERROR"
    lbs.ok("DELETE", "/load-balancers/x")
