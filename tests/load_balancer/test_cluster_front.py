"""k8s-engine-worker makes the address of a cluster as a member of its project: its real calls, at the real load-balancer-api and networking-api."""
import pytest
import requests
from services.k8s_engine_worker.app import main as w
from tests.networking_peer import Reply

from .test_nlb import server


def cluster(**more):
    return {"id": "cls-1234567890ab", "project_id": "p2", "network_id": "net-p2", "agent": True, "floating_network": None, **more}


@pytest.fixture
def front(lbs, monkeypatch):
    from shared.auth_middleware import require_auth
    lbs.m.app.dependency_overrides.pop(require_auth)   # nobody has a token here
    monkeypatch.setenv("LOAD_BALANCER_API_URL", "http://lb.test")
    monkeypatch.setenv("K8S_ENGINE_API_URL", "http://k8s.test")
    monkeypatch.setattr(w, "_later", {})
    lbs.told, lbs.lost, lbs.said = {}, None, []
    monkeypatch.setattr(w, "_tell", lambda cid, payload: lbs.told.update(payload))
    peers = {"put": None, **{m: getattr(requests, m) for m in ("get", "post", "delete")}}

    def send(method, url, **kw):
        if url.startswith("http://k8s.test"):
            lbs.said.append((method, url.rsplit("/", 1)[-1], kw.get("json")))
            return Reply(200, {})
        if not url.startswith("http://lb.test"):
            return requests.request(method.upper(), url, **kw)
        kw.pop("timeout")
        r = lbs.client.request(method, url.removeprefix("http://lb.test"), **kw)
        if lbs.lost and lbs.lost in url and method == "post":
            lbs.lost = None
            raise requests.Timeout("the answer got lost")
        return Reply(r.status_code, r.json() if r.content else None)
    for m in peers:
        monkeypatch.setattr(requests, m, lambda url, _m=m, **kw: send(_m, url, **kw))
    return lbs


# --- services of the type LoadBalancer ---

def service(sid="svc-1", ports=(("TCP", 80, 30080),), sources=(), sticky=False, on=None, **more):
    return {"id": sid, "lb_id": None, "floating_network": None, "gone": False, "applied": None, "rules": [],
            "spec": {"ports": [list(p) for p in ports], "sources": list(sources), "sticky": sticky, "on": on}, **more}


def node(i, **more):
    return {"server_id": f"srv-{i}", "name": f"n{i}", "ip": f"10.3.0.2{i}", "ready": True, "kube_ready": True, "drain_since": None, **more}


def serve(front, *services, nodes=None, **more):
    """One pass of the worker; what it tells about the services is kept in them, as k8s-engine-api does."""
    front.said.clear()
    w._services(cluster(status="ACTIVE", service_lb=True, name="c1", nodes=nodes or [node(1), node(2)], services=list(services), **more))
    for method, sid, body in front.said:
        for s in services:
            if s["id"] == sid and method == "post":
                s.update({k: v for k, v in body.items() if v is not None})
    return services[0]


def ovn(front):
    """{listener: where its connections go}, of every load balancer"""
    return {vip.rsplit(":", 1)[1] + "/" + r["protocol"]: to for r in front.ovn.tables["load_balancer"].values() for vip, to in r["vips"].items()}


def opened(front):
    net = front.net
    with net.db.SessionLocal() as db:
        group = db.query(net.models.SecurityGroup).filter_by(name="k8s-cls-1234567890ab-services").one()
        return sorted((r.protocol, r.port_min, r.port_max, r.remote_ip_prefix) for r in db.query(net.models.SecurityGroupRule).filter_by(security_group_id=group.id))


@pytest.fixture
def nodes(front):
    return [server(front, f"10.3.0.2{i}") for i in (1, 2)]


def test_a_service_gets_a_load_balancer_of_its_own(front, nodes):
    s = serve(front, service(ports=[("TCP", 80, 30080), ("UDP", 53, 30053)], floating_network="net-ext"))
    lb = row(front)
    assert (lb.id, lb.name, lb.project_id, lb.lb_type) == (s["lb_id"], "k8s-cls-1234567890ab-svc-1", "p2", "NLB")
    assert s["address"] == lb.vip_floating_ip and s["reason"] == ""
    assert ovn(front) == {"80/tcp": "10.3.0.21:30080,10.3.0.22:30080", "53/udp": "10.3.0.21:30053,10.3.0.22:30053"}
    assert opened(front) == [("tcp", "30080", "30080", "0.0.0.0/0"), ("udp", "30053", "30053", "0.0.0.0/0")]
    serve(front, s)
    assert front.said == []   # nothing to do


def test_a_service_changes(front, nodes):
    s = serve(front, service(ports=[("TCP", 80, 30080), ("TCP", 443, 30443)]))
    address = s["address"]
    assert address == row(front).vip_address
    s["spec"] |= {"ports": [["TCP", 80, 31000], ["TCP", 8080, 30808]], "sticky": True}
    serve(front, s)
    assert ovn(front) == {"80/tcp": "10.3.0.21:31000,10.3.0.22:31000", "8080/tcp": "10.3.0.21:30808,10.3.0.22:30808"} and s["address"] == address
    assert {tuple(r["selection_fields"]) for r in front.ovn.tables["load_balancer"].values()} == {("ip_src",)}
    assert [r[1] for r in opened(front)] == ["30808", "31000"]


def test_only_nodes_that_work_and_stay_get_connections(front, nodes):
    s = serve(front, service(), nodes=[node(1), node(2, kube_ready=False)])
    assert ovn(front) == {"80/tcp": "10.3.0.21:30080"}
    serve(front, s, nodes=[node(1, drain_since="2026-01-01T00:00:00"), node(2)])
    assert ovn(front) == {"80/tcp": "10.3.0.22:30080"}
    serve(front, s, nodes=[node(1, kube_ready=None), node(2, kube_ready=None)])   # the agent is silent: all stays as it is
    assert ovn(front) == {"80/tcp": "10.3.0.22:30080"}
    s["spec"]["on"] = ["n1"]
    serve(front, s)
    assert ovn(front) == {"80/tcp": "10.3.0.21:30080"}
    s["spec"]["on"] = []
    serve(front, s)
    assert ovn(front) == {"80/tcp": ""}


def test_only_the_named_sources_and_the_health_check_come_in(front, nodes):
    serve(front, service(sources=["192.0.2.0/24", "2001:db8::/32"]))
    with front.m.SessionLocal() as db:
        (check,) = [p.address for p in db.query(front.m.CheckPort)]
    assert [(p, a) for p, _, _, a in opened(front)] == sorted([("tcp", "192.0.2.0/24"), ("tcp", f"{check}/32")])


def test_a_service_goes_with_all_that_is_its(front, nodes):
    a, b = service(), service("svc-2", ports=[("TCP", 81, 30081)])
    serve(front, a, b)
    a["gone"] = True
    serve(front, a, b)
    assert ("delete", "svc-1", None) in front.said and set(ovn(front)) == {"81/tcp"} and [r[1] for r in opened(front)] == ["30081"]


def test_what_is_refused_is_told_and_tried_again_a_minute_later(front, nodes, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(w.time, "monotonic", lambda: now[0])
    front.limits["max_load_balancers"] = 1
    a, b = service(), service("svc-2")
    serve(front, a, b)
    assert a["reason"] == "" and "max_load_balancers" in b["reason"]
    front.limits.clear()
    serve(front, a, b)
    assert front.said == []
    now[0] += 61
    serve(front, a, b)
    assert b["reason"] == "" and b["address"]


@pytest.mark.parametrize("port, why", [(("SCTP", 80, 30080), "SCTP"), (("TCP", 80, 0), "node port")])
def test_what_a_load_balancer_cannot_do(front, nodes, port, why):
    assert why in serve(front, service(ports=[port]))["reason"]


@pytest.mark.parametrize("lost", ["/load-balancers", "/listeners", "/pools", "/health-monitors", "/members"])
def test_an_answer_that_gets_lost_makes_nothing_twice(front, nodes, lost):
    front.lost = lost
    s = serve(front, service())
    assert front.said == []
    serve(front, s)
    models = front.m.LoadBalancer, front.m.Listener, front.m.Pool, front.m.HealthMonitor, front.m.Member
    with front.m.SessionLocal() as db:
        assert [db.query(model).count() for model in models] == [1, 1, 1, 1, 2]
    assert s["address"]


def test_a_cluster_that_is_deleted_takes_them_along(front, nodes, monkeypatch):
    s = serve(front, service())
    c = cluster(status="DELETING", service_lb=True, name="c1", nodes=[], services=[s, service("svc-2")], key_id="k", worker_count=0, master_count=1)
    w._balancer(c)
    w.reconcile_cluster(c)
    assert front.ovn.tables["load_balancer"] == {} and ("delete", c["id"], None) in front.said
    with front.net.db.SessionLocal() as db:
        assert db.query(front.net.models.SecurityGroup).filter(front.net.models.SecurityGroup.name.like("k8s-%")).count() == 0


@pytest.mark.parametrize("status", ["CREATING", "DELETING", "ERROR"])
def test_a_cluster_that_does_not_work_gets_none(front, nodes, status):
    w._services({**cluster(status=status, nodes=[node(1)], services=[service()])})
    assert front.ovn.tables["load_balancer"] == {}


def row(lbs):
    with lbs.m.SessionLocal() as db:
        (lb,) = db.query(lbs.m.LoadBalancer).all()
        return lb


def test_the_whole_life(front):
    server(front, "10.3.0.21"), server(front, "10.3.0.22")
    c = cluster(floating_network="net-ext")
    w._balancer(c)
    lb = row(front)
    assert (lb.name, lb.project_id, lb.lb_type) == ("k8s-cls-1234567890ab", "p2", "NLB")
    assert front.told == {"lb_id": lb.id, "pool_id": c["pool_id"], "api_address": lb.vip_address, "public_address": lb.vip_floating_ip} and lb.vip_floating_ip
    a, b = ({"server_id": f"srv-{i}", "ip": f"10.3.0.2{i}", "ready": True} for i in (1, 2))
    vip = f"{lb.vip_address}:6443"

    def behind():
        (r,) = front.ovn.tables["load_balancer"].values()
        return r["vips"][vip]
    w._in_front(c, [a, {**b, "ready": False}])
    assert behind() == "10.3.0.21:6443"
    w._in_front(c, [a, b])
    assert behind() == "10.3.0.21:6443,10.3.0.22:6443" and len(front.ovn.tables["load_balancer_health_check"]) == 2
    w._in_front(c, [{**a, "drain_since": "2026-01-01T00:00:00"}, b])
    assert behind() == "10.3.0.22:6443"
    w._in_front(c, [{**b, "drain_since": "2026-01-01T00:00:00"}])
    assert behind() == "10.3.0.22:6443"   # one that goes is better than none
    assert w._delete_balancer(c) is True and front.ovn.tables["load_balancer"] == {}
    assert w._delete_balancer(c) is True   # asked for again


@pytest.mark.parametrize("lost", ["/load-balancers", "/listeners", "/pools", "/health-monitors"])
def test_every_part_is_made_once_although_an_answer_gets_lost(front, lost):
    front.lost = lost
    with pytest.raises(requests.Timeout) as e:
        w._balancer(cluster())
    assert w._passes(e.value) and front.told == {}
    w._balancer(cluster())
    models = front.m.LoadBalancer, front.m.Listener, front.m.Pool, front.m.HealthMonitor
    with front.m.SessionLocal() as db:
        assert [db.query(model).count() for model in models] == [1, 1, 1, 1]


def test_one_that_was_not_recorded_is_deleted_by_its_name(front):
    w._balancer(cluster())
    assert w._delete_balancer(cluster()) is True and front.ovn.tables["load_balancer"] == {}


def test_a_quota_is_said_and_ends_the_creation(front):
    front.limits["max_load_balancers"] = 0
    with pytest.raises(requests.HTTPError, match="load balancer: 413 .*quota|load balancer: 413 .*Quota") as e:
        w._balancer(cluster())
    assert not w._passes(e.value)


def test_a_cluster_of_before_has_no_load_balancer(front):
    assert w._delete_balancer(cluster(agent=False)) is True
    w._in_front(cluster(lb_id=None), [{"server_id": "s", "ip": "10.3.0.21", "ready": True}])
