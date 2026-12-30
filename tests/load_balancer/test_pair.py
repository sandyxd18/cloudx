"""ALBs on two nodes: both sides have what was asked, the address follows what the nodes say, and a side that is lost is made again."""
from datetime import datetime, timedelta

import pytest
from tests.load_balancer.test_alb import LONG_AGO, listener, row, status
from tests.networking_peer import net_ports

PAIR = "ACTIVE_STANDBY"


@pytest.fixture
def two(lbs, monkeypatch):
    """Nodes with a worker that can do it, and `runs`: the worker on a node does what it is told; `active` when it has the address."""
    hosts = ["node1", "node2"]
    monkeypatch.setattr(lbs.m.peers, "compute_hosts", lambda: list(hosts))
    monkeypatch.setattr(lbs.m.peers, "draining", lambda: set(lbs.drained))
    lbs.hosts, lbs.drained = hosts, []

    def here(*names, standby=True):
        for h in names:
            lbs.agent(h, what=f"?reports=true&certificates=fetch&chassis=c-{h}&standby={'true' if standby else 'false'}")

    def runs(host, active=False, error=None):
        state = lbs.agent(host, what=f"?reports=true&certificates=fetch&chassis=c-{host}&standby=true")
        applied = {x["lb"]["id"]: {"revision": x["lb"]["revision"], "error": error, **({"active": active} if x["lb"].get("side") else {})} for x in state["load_balancers"]}
        lbs.agent(host, "POST", "/report", json={"applied": applied, "running": list(applied)})
        return state["load_balancers"]

    def silent(host):
        with lbs.m.SessionLocal() as db:
            db.get(lbs.m.LBAgentHost, host).last_seen = LONG_AGO
            db.commit()
    lbs.here, lbs.runs, lbs.silent = here, runs, silent
    here("node1", "node2")
    return lbs


def new(lbs, code=201, **kw):
    r = lbs.client.post("/load-balancers", json={"name": "web", "lb_type": "ALB", "vip_network_id": "net-p2", **kw})
    assert r.status_code == code, r.text
    return r.json()


def up(lbs, **kw):
    lb = new(lbs, **kw)
    lbs.runs("node1", active=True), lbs.runs("node2")
    assert status(lbs, lb) == ("ACTIVE", None)
    return lb


def sides(lbs, lb):
    return {s["host"]: s["role"] for s in row(lbs, lb)["sides"]}


def ports(lbs, owner="cloudx:loadbalancer:side"):
    m = lbs.net.models
    with lbs.net.db.SessionLocal() as db:
        return {p.id: p for p in db.query(m.Port).filter_by(device_owner=owner)}


def failovers(lbs):
    return [(e["old_host"], e["new_host"]) for kind, e in lbs.events if kind == "load_balancer.failover"]


# ── Made ──────────────────────────────────────────────────────────────────────

def test_with_two_nodes_a_new_one_is_on_both(two):
    lb = new(two)
    assert (lb["topology"], lb["host"], lb["provisioning_status"]) == (PAIR, "node1", "PENDING_CREATE")
    own = {s["host"]: s["address"] for s in lb["sides"]}
    assert set(own) == {"node1", "node2"} and len({*own.values(), lb["vip_address"]}) == 3
    (a,), (b,) = two.runs("node1", active=True), two.agent("node2", what="?reports=true&standby=true")["load_balancers"]
    assert status(two, lb)[0] == "PENDING_CREATE"   # the other side does not have it yet
    assert (a["lb"]["side"]["address"], a["lb"]["peer"]["address"]) == (b["lb"]["peer"]["address"], b["lb"]["side"]["address"]) == (own["node1"], own["node2"])
    assert a["lb"]["side"]["priority"] > b["lb"]["side"]["priority"]
    two.runs("node2")
    assert status(two, lb) == ("ACTIVE", None) and row(two, lb)["operating_status"] == "ONLINE"
    assert sides(two, lb) == {"node1": "ACTIVE", "node2": "STANDBY"} and failovers(two) == []


def test_only_the_sides_reach_what_is_between_them(two):
    lb = up(two)
    listener(two, lb, 1024)
    m, own = two.net.models, sorted(f"{s['address']}/32" for s in lb["sides"])
    with two.net.db.SessionLocal() as db:
        rules = sorted((r.protocol, r.port_min, r.remote_ip_prefix) for r in db.query(m.SecurityGroupRule))
        groups = {p.security_group_ids for p in db.query(m.Port).filter(m.Port.device_owner.like("cloudx:loadbalancer%"))}
    # 1024 is open for everybody now, so haproxy talks to its peer on the next one
    assert rules == [("tcp", "1024", "0.0.0.0/0"), *(("tcp", "1025", a) for a in own), *(("vrrp", None, a) for a in own)] and len(groups) == 1


@pytest.mark.parametrize("why", ["one node", "an old worker"])
def test_when_it_cannot_be_two(two, why):
    if why == "one node":
        two.hosts.remove("node2")
    else:
        two.here("node2", standby=False)
    lb = new(two)
    assert (lb["topology"], lb["sides"]) == ("SINGLE", [])
    made = len(net_ports(two.net))
    assert "two enabled compute nodes" in new(two, 409, name="b", topology=PAIR)["detail"]
    assert len(net_ports(two.net)) == made and len(two.ok("GET", "/load-balancers")["load_balancers"]) == 1   # nothing is left of it


def test_nothing_is_left_when_networking_goes_away_halfway(two, monkeypatch):
    def down(*a, **k):
        raise two.m.requests.ConnectionError("down")
    monkeypatch.setattr(two.m.nodes, "reach_of", down)
    new(two, 503)
    assert net_ports(two.net) == {} and two.ok("GET", "/load-balancers")["load_balancers"] == []


def test_a_side_that_was_left_is_used_again(two):
    lb = new(two, topology="SINGLE")
    with two.m.SessionLocal() as db:
        db.add(two.m.LBSide(load_balancer_id=lb["id"], host="node2"))
        db.commit()
    assert set(s["host"] for s in two.ok("PUT", f"/load-balancers/{lb['id']}", topology=PAIR)["sides"]) == {"node1", "node2"}


def test_one_is_enough_when_asked(two):
    assert new(two, topology="SINGLE")["topology"] == "SINGLE" and ports(two) == {}
    assert two.client.post("/load-balancers", json={"name": "n", "lb_type": "NLB", "vip_network_id": "net-p2", "topology": PAIR}).status_code == 422
    assert two.nlb("n")["topology"] is None


def test_sides_count_as_load(two):
    two.hosts.append("node3")
    two.here("node3")
    assert [sorted(sides(two, new(two, name=n))) for n in "abc"] == [["node1", "node2"], ["node1", "node3"], ["node2", "node3"]]


def test_networking_that_is_away_while_the_sides_are_made(two, monkeypatch):
    real, calls = two.m.peers.net, []

    def flaky(method, path, *a, **k):
        if method == "POST" and "side" in str(k.get("json")):
            calls.append(path)
            if len(calls) == 2:
                raise two.m.requests.ConnectionError("down")
        return real(method, path, *a, **k)
    monkeypatch.setattr(two.m.peers, "net", flaky)
    lb = new(two)
    assert lb["provisioning_status"] == "ERROR" and two.runs("node1") == []
    two.m.controller.unfinished()
    two.runs("node1", active=True), two.runs("node2")
    assert status(two, lb) == ("ACTIVE", None) and len(ports(two)) == 2


# ── Changes ───────────────────────────────────────────────────────────────────

def test_a_change_is_there_when_both_have_it(two):
    lb = up(two)
    listener(two, lb)
    two.runs("node1", active=True)
    assert status(two, lb)[0] == "PENDING_UPDATE"
    two.runs("node2", error="line 9")
    assert status(two, lb) == ("ERROR", "node2: line 9") and row(two, lb)["operating_status"] == "DEGRADED"
    two.runs("node1", active=True)
    assert status(two, lb) == ("ERROR", "node2: line 9")
    two.runs("node2")
    assert status(two, lb) == ("ACTIVE", None) and row(two, lb)["operating_status"] == "ONLINE"


def test_one_that_is_single_gets_a_second_side_and_loses_it_again(two):
    lb = new(two, topology="SINGLE")
    two.runs("node1")
    got = two.ok("PUT", f"/load-balancers/{lb['id']}", topology=PAIR)
    assert got["topology"] == PAIR and got["provisioning_status"] == "PENDING_UPDATE"
    two.runs("node1", active=True), two.runs("node2")
    assert status(two, lb) == ("ACTIVE", None) and len(ports(two)) == 2
    got = two.ok("PUT", f"/load-balancers/{lb['id']}", topology="SINGLE")
    assert got["sides"] == [] and ports(two) == {}
    (x,) = two.runs("node1")
    assert "side" not in x["lb"] and two.runs("node2") == [] and status(two, lb) == ("ACTIVE", None)


def test_until_the_second_side_is_there_the_first_goes_on(two, monkeypatch):
    lb = new(two, topology="SINGLE")
    two.runs("node1")
    with monkeypatch.context() as mp:
        real = two.m.peers.net
        mp.setattr(two.m.peers, "net", lambda method, path, *a, **k: real(method, path, *a, **k) if method == "GET" else (_ for _ in ()).throw(two.m.requests.ConnectionError("down")))
        two.ok("PUT", f"/load-balancers/{lb['id']}", topology=PAIR)
    (x,) = two.runs("node1")
    assert "side" not in x["lb"] and status(two, lb)[0] == "ERROR" and two.runs("node2") == []


def test_its_own_group_is_needed(two):
    lb = new(two, topology="SINGLE")
    with two.m.SessionLocal() as db:
        db.get(two.m.LoadBalancer, lb["id"]).managed_security_group = False   # made before 2.0
        db.commit()
    assert "managed_security_group" in two.ok("PUT", f"/load-balancers/{lb['id']}", 409, topology=PAIR)["detail"]
    assert two.ok("PUT", f"/load-balancers/{lb['id']}", topology=PAIR, managed_security_group=True)["topology"] == PAIR


# ── The address moves ─────────────────────────────────────────────────────────

def test_the_node_that_has_the_address_is_the_host(two):
    lb = up(two)
    two.runs("node2", active=True)
    assert row(two, lb)["host"] == "node2" and sides(two, lb) == {"node1": "STANDBY", "node2": "ACTIVE"} and failovers(two) == [("node1", "node2")]
    two.runs("node1")
    assert row(two, lb)["host"] == "node2" and len(failovers(two)) == 1


def test_a_failover_on_request(two):
    lb = up(two)
    path = f"/load-balancers/{lb['id']}/failover"
    assert two.client.post(path).status_code == 403   # for admins
    two.as_({"sub": "a", "username": "a", "project_id": "p2", "role": "admin", "roles": ["admin"], "scope_type": "project"})
    two.ok("POST", path, 202)
    ask = lambda host: two.agent(host, what="?reports=true&standby=true")["load_balancers"][0]["lb"]["give_away"]   # noqa: E731
    assert ask("node1") and ask("node1") == ask("node1") and not ask("node2")
    two.runs("node2", active=True)
    assert not ask("node1") and not ask("node2") and failovers(two) == [("node1", "node2")]
    two.runs("node1", error="x")
    two.ok("POST", path, 409)   # there is nobody to take it
    two.runs("node1")
    two.silent("node1")
    two.ok("POST", path, 409)


def test_a_request_that_nobody_took_is_forgotten(two, monkeypatch):
    lb = up(two)
    two.as_({"sub": "a", "username": "a", "project_id": "p2", "role": "admin", "roles": ["admin"], "scope_type": "project"})
    two.ok("POST", f"/load-balancers/{lb['id']}/failover", 202)
    later = datetime.utcnow() + timedelta(seconds=61)
    monkeypatch.setattr(two.m.nodes, "now", lambda: later)
    assert two.agent("node1")["load_balancers"][0]["lb"]["give_away"] is None


def test_a_single_one_starts_on_another_node(two):
    lb = new(two, topology="SINGLE")
    two.runs("node1")
    two.as_({"sub": "a", "username": "a", "project_id": "p2", "role": "admin", "roles": ["admin"], "scope_type": "project"})
    assert two.ok("POST", f"/load-balancers/{lb['id']}/failover", 202)["host"] == "node2"
    assert two.chassis[-1] == "c-node2" and failovers(two) == [("node1", "node2")]
    two.hosts.remove("node1")
    two.ok("POST", f"/load-balancers/{lb['id']}/failover", 409)
    two.ok("POST", f"/load-balancers/{two.nlb('n')['id']}/failover", 400)


# ── Nodes that go ─────────────────────────────────────────────────────────────

def test_a_lost_side_is_made_again_on_another_node(two):
    lb = up(two)
    two.hosts.append("node3")
    two.here("node3")
    before = set(ports(two))
    two.silent("node1")
    two.m.controller.fail_over()
    assert sides(two, lb) == {"node2": "ACTIVE", "node3": "STANDBY"}
    two.m.controller.unfinished()
    assert len(set(ports(two)) & before) == 1 and len(ports(two)) == 2   # the port of the old side is gone, so what may run there is cut off
    two.runs("node2", active=True), two.runs("node3")
    assert status(two, lb) == ("ACTIVE", None) and two.runs("node1") == []


def test_without_another_node_one_side_goes_on(two):
    lb = up(two)
    two.silent("node2")
    two.m.controller.fail_over()
    assert row(two, lb)["operating_status"] == "DEGRADED" and set(sides(two, lb)) == {"node1", "node2"}
    listener(two, lb)   # and takes changes
    two.runs("node1", active=True)
    assert status(two, lb) == ("ACTIVE", None) and row(two, lb)["operating_status"] == "DEGRADED"
    two.here("node2")   # back, and it does not have the change yet
    two.m.controller.fail_over()
    two.runs("node2")
    assert status(two, lb) == ("ACTIVE", None) and row(two, lb)["operating_status"] == "ONLINE"


def test_both_nodes_are_lost(two):
    lb = up(two)
    two.hosts += ["node3", "node4"]
    two.here("node3", "node4")
    two.silent("node1"), two.silent("node2")
    two.m.controller.fail_over()
    assert set(sides(two, lb)) == {"node3", "node4"}


def test_a_node_that_is_emptied(two):
    """First the address goes to the other side, then a new side is made."""
    lb = up(two)
    two.hosts[:] = ["node2", "node3"]
    two.here("node3")
    two.drained.append("node1")
    two.m.controller.leave_drained()
    assert set(sides(two, lb)) == {"node1", "node2"} and two.agent("node1")["load_balancers"][0]["lb"]["give_away"]
    two.runs("node2", active=True)
    two.here("node1")
    two.m.controller.leave_drained()
    assert set(sides(two, lb)) == {"node2", "node3"} and row(two, lb)["host"] == "node2"


def test_a_node_that_is_emptied_and_no_third(two):
    lb = up(two)
    two.hosts[:] = ["node2"]
    two.drained.append("node1")
    two.m.controller.leave_drained()
    two.runs("node2", active=True)
    two.m.controller.leave_drained()
    assert sides(two, lb) == {"node1": "STANDBY", "node2": "ACTIVE"}   # the standby may stay until the node goes down


def test_a_single_one_leaves_a_node_that_is_emptied(two):
    lb = new(two, topology="SINGLE")
    two.runs("node1")
    two.hosts[:] = ["node2"]
    two.drained.append("node1")
    two.m.controller.leave_drained()
    assert row(two, lb)["host"] == "node2"


# ── Delete ────────────────────────────────────────────────────────────────────

def test_a_delete_waits_for_both(two):
    lb = up(two)
    two.ok("DELETE", f"/load-balancers/{lb['id']}", 202)
    two.agent("node1", "POST", "/report", json={"running": []})
    assert status(two, lb)[0] == "PENDING_DELETE" and len(ports(two)) == 2
    two.agent("node2", "POST", "/report", json={"running": []})
    two.ok("GET", f"/load-balancers/{lb['id']}", 404)
    assert net_ports(two.net) == {}


def test_a_delete_does_not_wait_for_a_node_that_is_gone(two):
    lb = up(two)
    two.silent("node1")
    two.ok("DELETE", f"/load-balancers/{lb['id']}", 202)
    two.agent("node2", "POST", "/report", json={"running": []})
    two.ok("GET", f"/load-balancers/{lb['id']}", 404)


# ── Certificates and statistics ───────────────────────────────────────────────

def test_both_nodes_get_the_key(two):
    from tests.pem import pair
    lb = up(two)
    cert = two.ok("POST", f"/load-balancers/{lb['id']}/certificates", 201, name="c", **pair("a.test"))
    listener(two, lb, 443, "HTTPS", certificate_id=cert["id"])
    for host in ("node1", "node2"):
        assert "PRIVATE KEY" in two.agent(host, what=f"/certificates/{cert['id']}")["pem"]
    r = two.client.get(f"/internal/lb-agent/node3/certificates/{cert['id']}", headers={"X-Internal-Token": "s3cret"})
    assert r.status_code == 404


def test_statistics_are_added_up(two, monkeypatch):
    lb = up(two)
    ls = listener(two, lb)
    pool = two.ok("POST", f"/listeners/{ls['id']}/pools", 201, name="p", protocol_port=80, members=[{"address": "10.3.0.50"}])
    (m,) = two.ok("GET", f"/pools/{pool['id']}/members")["members"]
    path = f"/load-balancers/{lb['id']}/stats"
    assert two.ok("GET", path)["requests"] == 0
    say = lambda host, **n: two.agent(host, "POST", "/statistics", json={"load_balancers": {lb["id"]: {lb["id"]: n, ls["id"]: n, m["id"]: {"errors": 1}, "gone": n}, "other": {}}})   # noqa: E731
    say("node1", requests=5, bytes_out=2 ** 40, active_connections=3)
    say("node1", requests=2, active_connections=1)
    say("node2", requests=1, active_connections=1)
    got = two.ok("GET", path)
    assert (got["requests"], got["bytes_out"], got["active_connections"]) == (8, 2 ** 40, 2)
    assert got["listeners"][0]["requests"] == 8 and got["listeners"][0]["name"] == "l80"
    assert (got["members"][0]["errors"], got["members"][0]["address"], got["members"][0]["requests"]) == (3, "10.3.0.50", 0)
    later = datetime.utcnow() + timedelta(minutes=5)
    monkeypatch.setattr(two.m.state, "now", lambda: later)
    assert two.ok("GET", path)["active_connections"] == 0   # nobody has said anything for a while
    two.as_({"sub": "x", "username": "x", "project_id": "p1", "role": "member", "roles": ["member"], "scope_type": "project"})
    two.ok("GET", path, 404)


def test_ovn_counts_nothing(two):
    got = two.ok("GET", f"/load-balancers/{two.nlb('n')['id']}/stats")
    assert got["requests"] is None and got["members"] == []


@pytest.mark.parametrize("fixed, code, why", [([], 400, "no IPv4 address"), ([{"ip_address": "fd00::2", "ip_version": 6}], 400, "no IPv4 address"),
                                              ([{"ip_address": "10.3.0.9", "subnet_id": "gone"}], 502, "VIP allocation failed")])
def test_an_address_that_cannot_be_used_is_given_back(two, monkeypatch, fixed, code, why):
    """The port of the VIP stayed in networking, one more with every attempt."""
    real, made = two.m.peers.net, []

    def net(method, path, *a, **k):
        if method == "GET" and path == "/subnets/gone":
            raise two.m.requests.ConnectionError("down")
        got = real(method, path, *a, **k)
        if method == "POST" and path == "/ports":
            made.append(got["id"])
            return {**got, "fixed_ips": fixed}
        return got
    monkeypatch.setattr(two.m.peers, "net", net)
    assert why in new(two, code)["detail"] and len(made) == 1 and net_ports(two.net) == {}


@pytest.mark.parametrize("answer", ["none", "504"])
def test_a_port_whose_making_was_not_answered_is_given_back(two, monkeypatch, answer):
    """Networking was slower than the load balancer waited, or than the proxy between them: it made the port, and nobody knew its id."""
    real, asked = two.m.peers.net, []

    def net(method, path, *a, **k):
        got = real(method, path, *a, **k)
        if method == "POST" and path == "/ports":
            asked.append(k.get("timeout"))
            if answer == "none":
                raise two.m.requests.ReadTimeout("read timed out")
            response = two.m.requests.Response()
            response.status_code = 504
            raise two.m.requests.HTTPError("504", response=response)
        return got
    monkeypatch.setattr(two.m.peers, "net", net)
    assert "VIP allocation failed" in new(two, 502)["detail"]
    assert net_ports(two.net) == {} and asked == [60]


def test_a_port_that_was_refused_is_not_looked_for(two, monkeypatch):
    real, calls = two.m.peers.net, []

    def net(method, path, *a, **k):
        calls.append(method)
        if method == "POST" and path == "/ports":
            response = two.m.requests.Response()
            response.status_code, response._content = 413, b'{"detail": "quota"}'
            raise two.m.requests.HTTPError("413", response=response)
        return real(method, path, *a, **k)
    monkeypatch.setattr(two.m.peers, "net", net)
    assert new(two, 413)["detail"] == "quota" and "DELETE" not in calls
