"""What the API answers about clusters with several masters; how they are made and upgraded is in test_roll.py."""
import datetime

import pytest
import yaml

from tests.k8s_engine.test_agent_api import AUTH, IH, k  # noqa: F401  (k is a fixture)


def masters(k, n=3):  # noqa: F811
    cid = k.cluster(workers=0, master_count=n).json()["id"]
    for i in range(1, n + 1):
        k.node(cid, f"m-{i}", role="master")
    return cid


def sync(k, cid, node, drained=(), emptied=(), down=False):  # noqa: F811
    rows = [{"name": f"m-{i}", "ready": True, "version": "v1.36.8+k3s1", "volumes": i} for i in (1, 2, 3)]
    return k.post(cid, "agent/sync", {"X-Cluster-Agent": k.peers.tokens()["agent"]}, node=node, nodes=None if down else rows, drained=list(drained), emptied=list(emptied)).json()


def later(k, cid, seconds):  # noqa: F811
    with k.m.SessionLocal() as db:
        db.get(k.m.K8sCluster, cid).agent_seen_at -= datetime.timedelta(seconds=seconds)
        db.commit()


def test_a_template_knows_the_version_of_its_image(k):  # noqa: F811
    assert k.template().json()["k8s_version"] is None   # not known, and not guessed
    assert k.template(k8s_version="v1.30.2+k3s1").json()["k8s_version"] == "v1.30.2+k3s1"
    k.peers.versions["img-1"] = "v1.36.8+k3s1"
    assert k.template().json()["k8s_version"] == "v1.36.8+k3s1"
    r = k.template(k8s_version="v1.37.4+k3s1")
    assert r.status_code == 400 and "v1.36.8+k3s1" in r.json()["detail"]


def test_one_agent_has_the_work(k):  # noqa: F811
    cid = masters(k)
    node = k.internal(cid)["nodes"][2]["id"]
    assert sync(k, cid, "m-1")["drain"] == []
    k.post(cid, f"nodes/{node}/drain")
    assert sync(k, cid, "m-2") == {**sync(k, cid, "m-2"), "drain": [], "leave": [], "leaving": False}
    got = sync(k, cid, "m-1")
    assert (got["drain"], got["masters"], got["leave"]) == (["m-3"], ["m-3"], [])
    later(k, cid, 31)   # the first is silent: another takes over, and then it is that one
    assert sync(k, cid, "m-2")["drain"] == ["m-3"] and sync(k, cid, "m-1")["drain"] == []
    assert [n["local_volumes"] for n in k.nodes(cid)] == [1, 2, 3]


def test_the_agent_of_a_master_that_goes_does_not_empty_it_itself(k):  # noqa: F811
    cid = masters(k, 1)
    sync(k, cid, "m-1")
    k.node(cid, "m-2", role="master")
    k.post(cid, f"nodes/{k.internal(cid)['nodes'][0]['id']}/drain")
    got = sync(k, cid, "m-1", drained=["m-1"], emptied=["m-1"])
    assert got["leaving"] is False and got["drain"] == got["leave"] == [] and k.internal(cid)["nodes"][0]["drained"] is False
    assert sync(k, cid, "m-2")["masters"] == ["m-1"]   # at once
    # Until its drain is over it has a vote in etcd: K3s has to start again there when it fails.
    assert sync(k, cid, "m-1", down=True)["leaving"] is False
    got = sync(k, cid, "m-2", emptied=["m-1"])
    assert (got["drain"], got["leave"]) == ([], ["m-1"])
    before = k.internal(cid)
    assert sync(k, cid, "m-1", down=True)["leaving"] is True and k.internal(cid) == before   # what it does not see changes nothing
    later(k, cid, 31)
    k.node(cid, "m-3", role="master")
    assert sync(k, cid, "m-3")["leave"] == ["m-1"]   # another agent goes on from there
    assert k.internal(cid)["nodes"][0]["drained"] is False
    sync(k, cid, "m-3", drained=["m-1"])
    assert k.internal(cid)["nodes"][0]["drained"] is True


def test_a_master_has_its_time_to_be_emptied_once(k):  # noqa: F811
    """Every agent counts again from the start when it takes over. In the lab that was longer than the time of the step."""
    cid = masters(k)
    ids = [n["id"] for n in k.internal(cid)["nodes"]]
    k.post(cid, f"nodes/{ids[2]}/drain")
    for seconds, drain, leave in ((280, ["m-3"], []), (30, [], ["m-3"])):
        with k.m.SessionLocal() as db:
            db.get(k.m.K8sNode, ids[2]).drain_since -= datetime.timedelta(seconds=seconds)
            db.commit()
        got = sync(k, cid, "m-1")
        assert (got["drain"], got["masters"], got["leave"]) == (drain, drain, leave)
    assert k.internal(cid)["nodes"][2]["drained"] is False   # still in etcd


def test_the_public_address(k):  # noqa: F811
    assert k.cluster(floating_network="nope").status_code == 400
    cid = k.cluster(floating_network="ext").json()["id"]
    assert k.internal(cid)["floating_network"] == "net-ext"
    k.post(cid, "status", lb_id="lb-1", pool_id="p-1", api_address="10.0.0.99", public_address="172.16.0.9")
    k.post(cid, "status", status="ACTIVE", status_reason="")
    got = k.c.get(f"/clusters/{cid}", headers=AUTH).json()
    assert (got["api_address"], got["public_address"]) == ("10.0.0.99", "172.16.0.9")
    config = yaml.safe_load(k.c.get(f"/clusters/{cid}/kubeconfig", headers=AUTH).json()["kubeconfig"])
    assert config["clusters"][0]["cluster"]["server"] == "https://172.16.0.9:6443"


@pytest.mark.parametrize("status, moves", [("UPGRADING", True), ("SCALING", False)])
def test_every_step_of_an_upgrade_has_the_full_time(k, status, moves):  # noqa: F811
    cid = masters(k)
    at = datetime.datetime(2026, 1, 1)
    for change in (lambda: k.node(cid, "m-9", role="master"), lambda: k.c.delete(f"/internal/k8s-engine/clusters/{cid}/nodes/{k.internal(cid)['nodes'][0]['id']}", headers=IH)):
        with k.m.SessionLocal() as db:
            cls = db.get(k.m.K8sCluster, cid)
            cls.status, cls.scaling_since = status, at
            db.commit()
        change()
        assert (k.internal(cid)["scaling_since"] != at.isoformat()) is moves


def test_a_failure_ends_the_wish_to_replace_a_node(k):  # noqa: F811
    cid = masters(k)
    with k.m.SessionLocal() as db:
        db.query(k.m.K8sNode).update({"replace": True})
        db.commit()
    assert all(n["replace"] for n in k.internal(cid)["nodes"])
    k.post(cid, "status", status="ACTIVE", status_reason="replacement failed: x")
    assert not any(n["replace"] for n in k.internal(cid)["nodes"])
