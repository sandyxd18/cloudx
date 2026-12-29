"""Services of the type LoadBalancer: what the agent says, what the worker is told, what the user sees."""
import pytest

from .test_agent_api import AUTH, k, user  # noqa: F401, F811

WEB = {"uid": "u1", "namespace": "shop", "name": "web", "ports": [["TCP", 80, 30080]], "sources": [], "sticky": False, "floating_network": None, "on": None}


class C:
    def __init__(self, k):  # noqa: F811
        self.k = k
        self.cid = k.cluster().json()["id"]
        k.node(self.cid, "m1", "master")

    def sync(self, *services, **more):
        rows = [{"name": "m1", "ready": True, "version": "v1.36.8+k3s1"}]
        r = self.k.post(self.cid, "agent/sync", {"X-Cluster-Agent": self.k.peers.tokens()["agent"]}, node="m1", nodes=rows, services=list(services), **more)
        assert r.status_code == 200, r.text
        return r.json()

    def told(self):
        return self.k.internal(self.cid)["services"]

    def made(self, i=0, **body):
        return self.k.post(self.cid, f"services/{self.told()[i]['id']}", **body)

    def shown(self, headers=AUTH):
        return self.k.c.get(f"/clusters/{self.cid}/services", headers=headers)


@pytest.fixture
def c(k):  # noqa: F811
    return C(k)


def test_from_the_service_to_its_address(c):
    assert c.sync(WEB)["services"] == {"u1": {"address": None, "reason": None}}
    (told,) = c.told()
    assert {f: told[f] for f in ("gone", "lb_id", "applied", "rules", "floating_network")} == {"gone": False, "lb_id": None, "applied": None, "rules": [], "floating_network": None}
    assert told["spec"] == {"ports": [["TCP", 80, 30080]], "sources": [], "sticky": False, "on": None}
    assert c.shown().json()[0]["status"] == "PENDING"
    assert c.made(lb_id="lb-7", address="10.0.0.50", applied="h1", rules=[["tcp", 30080, "0.0.0.0/0"]], reason="").status_code == 200
    assert c.sync(WEB)["services"] == {"u1": {"address": "10.0.0.50", "reason": None}}
    assert c.told()[0]["id"] == told["id"] and (c.told()[0]["applied"], c.told()[0]["rules"]) == ("h1", [["tcp", 30080, "0.0.0.0/0"]])
    (shown,) = c.shown().json()
    assert shown == {"id": told["id"], "namespace": "shop", "name": "web", "status": "ACTIVE", "reason": None, "address": "10.0.0.50", "load_balancer_id": "lb-7",
                     "ports": [{"protocol": "TCP", "port": 80, "node_port": 30080}], "source_ranges": [], "floating_network": None}


def test_a_changed_service_keeps_its_load_balancer(c):
    c.sync(WEB)
    c.made(lb_id="lb-7", address="10.0.0.50", applied="h1")
    c.sync({**WEB, "ports": [["TCP", 80, 30080], ["TCP", 443, 30443]], "sources": ["10.0.0.0/8"]})
    (told,) = c.told()
    assert (told["lb_id"], told["applied"], len(told["spec"]["ports"]), told["spec"]["sources"]) == ("lb-7", "h1", 2, ["10.0.0.0/8"])


def test_a_service_that_is_gone_takes_its_load_balancer_along(c):
    c.sync(WEB)
    c.made(lb_id="lb-7", address="10.0.0.50")
    assert c.sync()["services"] == {} and c.told()[0]["gone"] is True and c.shown().json()[0]["status"] == "DELETING"
    sid = c.told()[0]["id"]
    from .test_agent_api import IH
    path = f"/internal/k8s-engine/clusters/{c.cid}/services/{sid}"
    assert c.k.c.delete(path).status_code == 401
    assert [c.k.c.delete(path, headers=IH).status_code for _ in range(2)] == [204, 404] and c.told() == []


def test_another_public_network_is_another_load_balancer(c):
    c.sync(WEB)
    c.made(lb_id="lb-7", address="10.0.0.50")
    assert c.sync({**WEB, "floating_network": "ext"})["services"] == {"u1": {"address": None, "reason": None}}
    assert [(s["gone"], s["lb_id"], s["floating_network"]) for s in c.told()] == [(True, "lb-7", None), (False, None, "ext")]


def test_what_went_wrong_is_told(c):
    c.sync(WEB)
    c.made(reason="Quota exceeded")
    assert c.sync(WEB)["services"] == {"u1": {"address": None, "reason": "Quota exceeded"}}
    assert (c.shown().json()[0]["status"], c.shown().json()[0]["reason"]) == ("ERROR", "Quota exceeded")
    c.made(lb_id="lb-7", address="10.0.0.50", reason="")
    assert c.shown().json()[0]["status"] == "ACTIVE"


def test_an_agent_that_says_nothing_of_services_changes_none(c):
    """Such as one of the release before."""
    c.sync(WEB)
    c.k.post(c.cid, "agent/sync", {"X-Cluster-Agent": c.k.peers.tokens()["agent"]}, node="m1", nodes=[])
    assert c.told()[0]["gone"] is False


def test_a_cluster_with_the_servicelb_of_k3s_keeps_it(c):
    """Every master of a cluster has to say the same about it, so it is as the cluster was made."""
    assert c.k.internal(c.cid)["service_lb"] is True
    with c.k.m.SessionLocal() as db:
        db.get(c.k.m.K8sCluster, c.cid).service_lb = None
        db.commit()
    assert c.sync(WEB)["services"] == {} and c.told() == [] and c.k.internal(c.cid)["service_lb"] is False


def test_who_sees_the_services(c):
    c.sync(WEB)
    assert c.shown(user("proj-2")).status_code == 404 and c.shown({}).status_code == 401


def test_the_services_go_with_the_cluster(c):
    from .test_agent_api import IH
    c.sync(WEB)
    assert c.k.c.delete(f"/internal/k8s-engine/clusters/{c.cid}", headers=IH).status_code == 204
    with c.k.m.SessionLocal() as db:
        assert db.query(c.k.m.K8sService).count() == 0
