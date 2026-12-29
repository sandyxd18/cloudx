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
    lbs.told, lbs.lost = {}, None
    monkeypatch.setattr(w, "_tell", lambda cid, payload: lbs.told.update(payload))
    peers = {m: getattr(requests, m) for m in ("get", "post", "delete")}

    def send(method, url, **kw):
        if not url.startswith("http://lb.test"):
            return peers[method](url, **kw)
        kw.pop("timeout")
        r = lbs.client.request(method, url.removeprefix("http://lb.test"), **kw)
        if lbs.lost and lbs.lost in url and method == "post":
            lbs.lost = None
            raise requests.Timeout("the answer got lost")
        return Reply(r.status_code, r.json() if r.content else None)
    for m in peers:
        monkeypatch.setattr(requests, m, lambda url, _m=m, **kw: send(_m, url, **kw))
    return lbs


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
