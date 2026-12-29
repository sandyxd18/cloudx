"""The number of workers follows the pods, between two limits."""
import datetime

import pytest

from .test_agent_api import AUTH, IH, k, user  # noqa: F401, F811


class C:
    def __init__(self, k, workers=2, **body):  # noqa: F811
        self.k, self.cid = k, k.cluster(workers=workers, **body).json()["id"]
        k.node(self.cid, "m1", "master")
        for i in range(workers):
            k.node(self.cid, f"w{i + 1}")
        self.status("ACTIVE")
        k.events.clear()

    def status(self, status, **more):
        assert self.k.post(self.cid, "status", status=status, **more).status_code == 200

    def limits(self, low, high, headers=AUTH):
        return self.k.c.put(f"/clusters/{self.cid}/autoscaler", json={"min_workers": low, "max_workers": high}, headers=headers)

    def sync(self, grow=0, spare=None, size=None, node="m1"):
        names = ["m1"] + [n["name"] for n in self.k.internal(self.cid)["nodes"] if n["role"] == "worker"]
        return self.k.post(self.cid, "agent/sync", {"X-Cluster-Agent": self.k.peers.tokens()["agent"]}, node=node,
                           nodes=[{"name": n, "ready": True, "version": "v1.36.8+k3s1"} for n in names], scale={"grow": grow, "spare": spare, "size": size}).json()

    def now(self):
        out = self.k.c.get(f"/clusters/{self.cid}", headers=AUTH).json()
        return out["status"], out["worker_count"]

    def later(self, minutes):
        with self.k.m.SessionLocal() as db:
            cls = db.get(self.k.m.K8sCluster, self.cid)
            cls.scale_hold = cls.scale_hold and cls.scale_hold - datetime.timedelta(minutes=minutes)
            db.commit()


@pytest.fixture
def c(k):  # noqa: F811
    return C(k)


def test_it_is_off_until_somebody_sets_the_limits(c):
    assert c.sync(grow=3)["scale"] is None and c.now() == ("ACTIVE", 2)
    out = c.limits(1, 5)
    assert out.status_code == 200 and (out.json()["min_workers"], out.json()["max_workers"]) == (1, 5)
    assert c.sync(grow=2)["scale"] == {"size": None} and c.now() == ("SCALING", 4)
    ((kind, event),) = c.k.events
    assert (kind, event["change"], event["worker_count"]) == ("cluster.update", "autoscale", 4)
    assert c.k.internal(c.cid)["scaling_since"]


def test_never_more_than_the_maximum(c):
    c.limits(1, 3)
    c.sync(grow=9)
    assert c.now() == ("SCALING", 3)
    c.k.node(c.cid, "w3")
    c.status("ACTIVE")
    c.sync(grow=9)
    assert c.now() == ("ACTIVE", 3)


def test_the_worker_that_is_not_needed_goes_and_no_other(c):
    c.limits(1, 5)
    c.sync(spare="w1")
    assert c.now() == ("SCALING", 1)
    assert {n["name"]: n["surplus"] for n in c.k.internal(c.cid)["nodes"]} == {"m1": False, "w1": True, "w2": False}
    c.status("ACTIVE")
    assert not any(n["surplus"] for n in c.k.internal(c.cid)["nodes"])


@pytest.mark.parametrize("low, spare", [(2, "w1"), (1, "m1"), (1, "somebody")])
def test_what_never_goes(c, low, spare):
    c.limits(low, 5)
    c.sync(spare=spare)
    assert c.now() == ("ACTIVE", 2)


def test_only_a_cluster_with_nothing_else_to_do(c):
    c.limits(1, 5)
    c.status("SCALING")
    c.sync(grow=1)
    assert c.now() == ("SCALING", 2)


def test_after_a_failure_it_waits_ten_minutes(c):
    c.limits(1, 5)
    c.sync(grow=2)
    c.status("ACTIVE", status_reason="scaling failed: 413 Quota exceeded", count_workers=True)
    c.sync(grow=2)
    assert c.now() == ("ACTIVE", 2)
    c.later(10)
    c.sync(grow=2)
    assert c.now() == ("SCALING", 4)
    c.status("ACTIVE", status_reason="")
    c.sync(grow=1)
    assert c.now() == ("SCALING", 5)


def test_a_scale_by_hand_ends_that_wait(c):
    c.limits(0, 5)
    c.status("ACTIVE", status_reason="scaling failed: x")
    c.k.c.post(f"/clusters/{c.cid}/scale", json={"worker_count": 2}, headers=AUTH)
    c.status("ACTIVE", status_reason="")
    c.sync(grow=1)
    assert c.now() == ("SCALING", 3)


def test_back_to_the_minimum_after_a_failure_left_fewer(c):
    c.limits(2, 5)
    c.k.c.delete(f"/internal/k8s-engine/clusters/{c.cid}/nodes/{c.k.internal(c.cid)['nodes'][-1]['id']}", headers=IH)
    c.status("ACTIVE", status_reason="scaling failed: x", count_workers=True)
    c.later(10)
    c.sync()
    assert c.now() == ("SCALING", 2)


def test_the_room_of_a_worker_is_remembered_until_the_template_changes(c):
    c.limits(0, 5)
    c.sync(size=[2, 4096, 110])
    assert c.sync()["scale"] == {"size": [2, 4096, 110]}
    with c.k.m.SessionLocal() as db:
        cls = db.get(c.k.m.K8sCluster, c.cid)
        cls.next_template_id = cls.template_id
        db.commit()
    c.status(None, masters_done=True)
    assert c.sync()["scale"] == {"size": None}


def test_another_master_does_not_decide(c):
    c.limits(1, 5)
    c.k.node(c.cid, "m2", "master")
    c.sync()
    assert c.sync(grow=1, node="m2").get("scale") is None and c.now() == ("ACTIVE", 2)


@pytest.mark.parametrize("low, high, code, why", [(3, 2, 422, "min_workers"), (-1, 2, 422, ""), (0, 101, 422, ""), (0, 0, 422, ""), (3, 5, 409, "2 workers"), (0, 1, 409, "2 workers")])
def test_limits_that_are_refused(c, low, high, code, why):
    r = c.limits(low, high)
    assert r.status_code == code and why in r.text


def test_a_scale_by_hand_stays_within_the_limits(c):
    c.limits(1, 3)
    r = c.k.c.post(f"/clusters/{c.cid}/scale", json={"worker_count": 4}, headers=AUTH)
    assert r.status_code == 409 and "1 to 3" in r.json()["detail"]
    assert c.k.c.delete(f"/clusters/{c.cid}/autoscaler", headers=AUTH).json()["max_workers"] is None
    assert c.k.c.post(f"/clusters/{c.cid}/scale", json={"worker_count": 4}, headers=AUTH).status_code == 200


def test_a_new_cluster_with_limits(k):  # noqa: F811
    out = k.cluster(workers=1, min_workers=1, max_workers=4)
    assert out.status_code == 201 and (out.json()["min_workers"], out.json()["max_workers"]) == (1, 4)
    for bad in ({"min_workers": 2, "max_workers": 4}, {"max_workers": 0}, {"min_workers": 1}, {"min_workers": 3, "max_workers": 2}):
        assert k.cluster(workers=1, **bad).status_code == 422, bad
    assert k.cluster(workers=1, max_workers=2).json()["min_workers"] == 0


def test_who_may_set_them(c):
    assert c.limits(1, 5, user("proj-2")).status_code == 404 and c.limits(1, 5, {}).status_code == 401
    with c.k.m.SessionLocal() as db:
        db.get(c.k.m.K8sCluster, c.cid).agent_hash = None
        db.commit()
    assert "agent" in c.limits(1, 5).json()["detail"]
