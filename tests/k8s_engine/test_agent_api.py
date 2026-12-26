"""Part A of the Kubernetes service: templates that are used, tokens in key-manager, the agent of a cluster, quota, events."""
from __future__ import annotations

import base64
import hashlib
import importlib
import os
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from jose import jwt

IH = {"X-Internal-Token": "t" * 32}
CA = base64.b64encode(b"-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n").decode()


def user(project="proj-1", role="member"):
    return {"Authorization": "Bearer " + jwt.encode({"project_id": project, "role": role, "sub": "usr-1"}, os.environ["AUTH_SECRET_KEY"], algorithm="HS256")}


AUTH = user()


class Ctx:
    def __init__(self, m, peers):
        self.m, self.c, self.peers, self.events = m, TestClient(m.app), peers, []
        m.publish_event = lambda kind, payload: self.events.append((kind, payload))

    def template(self, **body):
        return self.c.post("/cluster-templates", json={"name": "t", "image_id": "k3s-ubuntu", **body}, headers=AUTH)

    def cluster(self, name="c1", workers=1, **body):
        tpl = self.template().json()["id"]
        return self.c.post("/clusters", json={"name": name, "template_id": tpl, "worker_count": workers, "network_id": "n1", **body}, headers=AUTH)

    def internal(self, cid):
        return next(x for x in self.c.get("/internal/k8s-engine/clusters", headers=IH).json() if x["id"] == cid)

    def post(self, cid, path, headers=IH, **body):
        return self.c.post(f"/internal/k8s-engine/clusters/{cid}/{path}", json=body, headers=headers)

    def node(self, cid, name, role="worker", ready=True):
        nid = self.post(cid, "nodes", server_id=f"srv-{name}", role=role, name=name).json()["id"]
        if ready:
            with self.m.SessionLocal() as db:
                db.get(self.m.K8sNode, nid).ready = True
                db.commit()
        return nid

    def sync(self, cid, nodes=(), drained=(), token=None):
        rows = [{"name": n, "ready": r, "version": "v1.30.2+k3s1"} for n, r in nodes]
        return self.post(cid, "agent/sync", {"X-Cluster-Agent": token or self.peers.tokens()["agent"]}, nodes=rows, drained=list(drained))

    def nodes(self, cid):
        return self.c.get(f"/clusters/{cid}/nodes", headers=AUTH).json()


@pytest.fixture
def k(monkeypatch, tmp_path, peers):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'k.sqlite'}")
    monkeypatch.setenv("INTERNAL_TOKEN", "t" * 32)
    import services.k8s_engine.app.main as m
    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    return Ctx(m, peers)


# --- templates ------------------------------------------------------------------------------------------------------

def test_a_template_keeps_the_id_of_its_image_and_asks_as_the_caller(k):
    r = k.template()
    assert r.status_code == 201 and r.json()["image_id"] == "img-1"
    asked = {path: headers for _, path, headers in k.peers.seen}
    assert set(asked) == {"images/k3s-ubuntu", "flavors/m1.medium", "flavors/m1.small"}
    assert all(h.get("authorization") == AUTH["Authorization"] and "X-Internal-Token" not in h for h in asked.values())


@pytest.mark.parametrize("body, what", [({"image_id": "nope"}, "image nope"), ({"master_flavor": "huge"}, "flavor huge"), ({"worker_flavor": "tiny"}, "flavor tiny")])
def test_a_template_of_something_that_is_not_there(k, body, what):
    r = k.template(**body)
    assert r.status_code == 400 and what in r.json()["detail"]


def test_a_template_while_compute_is_away(k):
    k.peers.away.add("flavors/")
    assert k.template().status_code == 503


def test_a_cluster_of_a_template_whose_flavor_is_gone(k):
    """Templates of before were never checked, and a flavor can be deleted."""
    tpl = k.template().json()["id"]
    k.peers.flavors.clear()
    r = k.c.post("/clusters", json={"name": "c1", "template_id": tpl, "network_id": "n1"}, headers=AUTH)
    assert r.status_code == 400 and "flavor m1.medium" in r.json()["detail"] and k.peers.secrets == {}


def test_the_worker_is_told_what_the_template_says(k):
    got = k.internal(k.cluster().json()["id"])
    assert (got["image"], got["master_flavor"], got["worker_flavor"], got["agent"]) == ("img-1", "m1.medium", "m1.small", True)


# --- tokens ---------------------------------------------------------------------------------------------------------

def test_the_tokens_of_a_cluster_are_only_in_key_manager(k):
    cid = k.cluster().json()["id"]
    (secret,), tokens = k.peers.secrets.values(), k.peers.tokens()
    assert secret["project_id"] == "service" and set(tokens) == {"join", "admin", "agent"} and len(set(tokens.values())) == 3
    with k.m.SessionLocal() as db:
        row = {c.name: getattr(db.get(k.m.K8sCluster, cid), c.name) for c in k.m.K8sCluster.__table__.columns}
    assert row["key_id"] == "key-1" and not [n for n, v in row.items() if v in tokens.values()]
    text = str(k.internal(cid)) + str(k.c.get(f"/clusters/{cid}", headers=AUTH).json())
    assert not [t for t in tokens.values() if t in text]


def test_no_cluster_while_key_manager_is_away(k):
    tpl = k.template().json()["id"]
    k.peers.away.add("internal/secrets")
    assert k.c.post("/clusters", json={"name": "c1", "template_id": tpl, "network_id": "n1"}, headers=AUTH).status_code == 502
    assert k.c.get("/clusters", headers=AUTH).json() == []


def test_the_key_goes_with_the_cluster(k):
    cid = k.cluster().json()["id"]
    assert k.c.delete(f"/internal/k8s-engine/clusters/{cid}", headers=IH).status_code == 204 and k.peers.secrets == {}


def old(k, nodes=0):
    """A cluster of before: its tokens are in the database."""
    cid = k.cluster().json()["id"]
    k.peers.secrets.clear()
    with k.m.SessionLocal() as db:
        c = db.get(k.m.K8sCluster, cid)
        c.key_id = c.join_hash = c.agent_hash = None
        c.join_token, c.admin_token, c.master_ip, c.status = "join-of-before", "admin-of-before", "10.0.0.5", "ACTIVE"
        db.commit()
    for i in range(nodes):
        k.post(cid, "nodes", server_id=f"s{i}", role="worker" if i else "master")
    return cid


def test_the_tokens_of_an_old_cluster_move_to_key_manager(k):
    cid = old(k, nodes=2)
    assert k.internal(cid)["key_id"] is None and k.internal(cid)["image"] is None   # its servers are of the worker's configuration
    assert k.post(cid, "seal").status_code == 200 and k.post(cid, "seal").status_code == 200
    assert len(k.peers.secrets) == 1 and k.peers.tokens() == {"join": "join-of-before", "admin": "admin-of-before"}
    with k.m.SessionLocal() as db:
        c = db.get(k.m.K8sCluster, cid)
        assert (c.key_id, c.join_token, c.admin_token, c.agent_hash) == ("key-1", None, None, None)
    assert k.internal(cid)["agent"] is False
    assert k.post(cid, "ready", {"X-Cluster-Token": "join-of-before"}, role="worker", ip="10.0.0.6").status_code == 200
    assert "token: admin-of-before" in k.c.get(f"/clusters/{cid}/kubeconfig", headers=AUTH).json()["kubeconfig"]


def test_an_old_cluster_works_before_its_tokens_moved(k):
    cid = old(k, nodes=2)
    assert k.post(cid, "ready", {"X-Cluster-Token": "join-of-before"}, role="worker", ip="10.0.0.6").status_code == 200
    assert "token: admin-of-before" in k.c.get(f"/clusters/{cid}/kubeconfig", headers=AUTH).json()["kubeconfig"]


def test_an_old_cluster_without_a_server_gets_an_agent(k):
    cid = old(k)
    k.post(cid, "seal")
    assert set(k.peers.tokens()) == {"join", "admin", "agent"} and k.internal(cid)["agent"] is True and k.internal(cid)["image"] == "img-1"


def test_tokens_do_not_move_while_key_manager_is_away(k):
    cid = old(k, nodes=1)
    k.peers.away.add("internal/secrets")
    assert k.post(cid, "seal").status_code == 502
    assert "token: admin-of-before" in k.c.get(f"/clusters/{cid}/kubeconfig", headers=AUTH).json()["kubeconfig"]


# --- ready and kubeconfig -------------------------------------------------------------------------------------------

def test_the_master_reports_with_the_token_of_the_agent_and_sends_its_ca(k):
    cid, t = k.cluster().json()["id"], k.peers.tokens()
    k.node(cid, "c1-m", "master", ready=False)
    body = {"role": "master", "ip": "10.0.0.5", "node_name": "c1-m", "ca": CA}
    for headers in ({"X-Cluster-Token": t["join"]}, {"X-Cluster-Agent": t["join"]}, {}):   # every worker has the join token
        assert k.post(cid, "ready", headers, **body).status_code == 401
    assert k.post(cid, "ready", {"X-Cluster-Agent": t["agent"]}, **body).status_code == 200
    k.post(cid, "status", status="ACTIVE")
    conf = yaml.safe_load(k.c.get(f"/clusters/{cid}/kubeconfig", headers=AUTH).json()["kubeconfig"])
    server = conf["clusters"][0]["cluster"]
    assert server == {"server": "https://10.0.0.5:6443", "certificate-authority-data": CA, "tls-server-name": "kubernetes.default.svc"}
    assert conf["users"][0]["user"] == {"token": t["admin"]}


@pytest.mark.parametrize("ca", ["not base64!", base64.b64encode(b"hello").decode(), "A" * 20000, CA + "\n    x: y"])
def test_a_ca_that_is_none_is_refused(k, ca):
    cid = k.cluster().json()["id"]
    k.node(cid, "c1-m", "master", ready=False)
    assert k.post(cid, "ready", {"X-Cluster-Agent": k.peers.tokens()["agent"]}, role="master", ip="10.0.0.5", node_name="c1-m", ca=ca).status_code == 422


def test_kubeconfig_of_an_old_cluster_and_without_key_manager(k):
    cid = old(k, nodes=1)
    assert "insecure-skip-tls-verify: true" in k.c.get(f"/clusters/{cid}/kubeconfig", headers=AUTH).json()["kubeconfig"]
    k.post(cid, "seal")
    k.peers.away.add("internal/secrets")
    assert k.c.get(f"/clusters/{cid}/kubeconfig", headers=AUTH).status_code == 502


def test_a_worker_is_found_by_its_name(k):
    cid = k.cluster(workers=2).json()["id"]
    k.node(cid, "w-1", ready=False), k.node(cid, "w-2", ready=False)
    assert k.post(cid, "ready", {"X-Cluster-Token": k.peers.tokens()["join"]}, role="worker", ip="10.0.0.7", node_name="w-2").status_code == 200
    assert [(n["name"], n["ip"], n["ready"]) for n in k.internal(cid)["nodes"]] == [("w-1", None, False), ("w-2", "10.0.0.7", True)]
    assert k.post(cid, "ready", {"X-Cluster-Token": k.peers.tokens()["join"]}, role="worker", ip="10.0.0.9", node_name="w-9").status_code == 404


# --- agent ----------------------------------------------------------------------------------------------------------

def test_the_agent_gets_its_program_and_knows_its_version(k):
    cid = k.cluster().json()["id"]
    url, h = f"/internal/k8s-engine/clusters/{cid}/agent", {"X-Cluster-Agent": k.peers.tokens()["agent"]}
    assert k.c.get(url).status_code == 401 and k.c.get(url, headers={"X-Cluster-Agent": "wrong"}).status_code == 401
    assert k.c.get(url.replace(cid, "cls-nope"), headers=h).status_code == 401
    code = k.c.get(url, headers=h).content
    assert code == (Path(k.m.__file__).parent / "agent.py").read_bytes()
    assert k.sync(cid).json()["version"] == hashlib.sha256(code).hexdigest()
    assert k.sync(cid, token="wrong").status_code == 401


def test_the_agent_of_another_cluster_is_refused(k):
    a, b = k.cluster("a").json()["id"], k.cluster("b").json()["id"]
    assert k.sync(a, token=k.peers.tokens(2)["agent"]).status_code == 401 and k.sync(b, token=k.peers.tokens(2)["agent"]).status_code == 200


def test_nodes_are_shown_as_the_agent_sees_them(k):
    cid = k.cluster(workers=3).json()["id"]
    for name, ready in (("w-1", True), ("w-2", True), ("w-3", False)):
        k.node(cid, name, ready=ready)
    assert {n["name"]: n["status"] for n in k.nodes(cid)} == {"w-1": "UNKNOWN", "w-2": "UNKNOWN", "w-3": "BUILDING"}
    k.sync(cid, [("w-1", True), ("w-2", False)])
    got = {n["name"]: n for n in k.nodes(cid)}
    assert {n: v["status"] for n, v in got.items()} == {"w-1": "READY", "w-2": "NOT_READY", "w-3": "BUILDING"}
    assert got["w-1"]["version"] == "v1.30.2+k3s1" and got["w-1"]["server_id"] == "srv-w-1"
    with k.m.SessionLocal() as db:   # the agent is silent
        db.get(k.m.K8sCluster, cid).agent_seen_at -= k.m.datetime.timedelta(minutes=5)
        db.commit()
    assert {n["status"] for n in k.nodes(cid)} == {"UNKNOWN", "BUILDING"}


def test_nodes_of_an_old_cluster_and_of_another_project(k):
    cid = old(k, nodes=2)
    assert [(n["role"], n["status"], n["name"]) for n in k.nodes(cid)] == [("master", "BUILDING", None), ("worker", "BUILDING", None)]
    assert k.c.get(f"/clusters/{cid}/nodes", headers=user("proj-2")).status_code == 404


def test_a_node_is_drained_and_forgotten(k):
    cid = k.cluster(workers=2).json()["id"]
    prefix = f"c1-{cid[-6:]}-worker-"
    one, two = k.node(cid, prefix + "1"), k.node(cid, prefix + "2")
    seen = [(prefix + "1", True), (prefix + "2", True), ("a-node-of-the-user", True)]
    assert {x: k.sync(cid, seen).json()[x] for x in ("drain", "forget")} == {"drain": [], "forget": []}
    assert k.post(cid, f"nodes/{two}/drain").status_code == 200
    since = k.internal(cid)["nodes"][1]["drain_since"]
    k.post(cid, f"nodes/{two}/drain")
    assert since and k.internal(cid)["nodes"][1]["drain_since"] == since   # asked for again: the time goes on
    assert k.sync(cid, seen).json()["drain"] == [prefix + "2"] and k.nodes(cid)[1]["status"] == "DRAINING"
    assert k.internal(cid)["nodes"][1]["drained"] is False
    assert k.sync(cid, seen, [prefix + "2"]).json()["drain"] == [] and k.internal(cid)["nodes"][1]["drained"] is True
    k.c.delete(f"/internal/k8s-engine/clusters/{cid}/nodes/{two}", headers=IH)
    assert k.sync(cid, seen).json()["forget"] == [prefix + "2"]
    assert one


def test_a_node_that_is_not_in_the_cluster_needs_no_drain(k):
    cid = k.cluster().json()["id"]
    nid = k.node(cid, "w-1")
    k.post(cid, f"nodes/{nid}/drain")
    k.sync(cid, [])
    assert k.internal(cid)["nodes"][0]["drained"] is True


def test_a_drain_needs_the_node_of_the_cluster(k):
    a, b = k.cluster("a").json()["id"], k.cluster("b").json()["id"]
    nid = k.node(a, "w-1")
    assert k.post(b, f"nodes/{nid}/drain").status_code == 404 and k.post(a, f"nodes/{nid}/drain", {}).status_code in (401, 403)


# --- quota, policy, events ------------------------------------------------------------------------------------------

def test_quota_of_the_project(k):
    k.peers.limits = {"max_clusters": 1}
    assert k.cluster().status_code == 201
    r = k.cluster("c2")
    assert r.status_code == 413 and "max_clusters" in r.json()["detail"] and len(k.peers.secrets) == 1


def test_quota_of_the_domain(k):
    k.peers.limits = {"max_clusters": 5, "domain": {"domain_id": "d1", "project_ids": ["proj-1", "proj-9"], "caps": {"max_clusters": 1}}}
    assert k.cluster().status_code == 201 and k.cluster("c2").status_code == 413


def test_a_quota_that_cannot_be_read_does_not_stop_anyone(k):
    k.peers.away.add("/quota")
    assert k.cluster().status_code == 201


def test_events(k):
    cid = k.cluster().json()["id"]
    k.post(cid, "status", status="ACTIVE", status_reason="")
    k.c.post(f"/clusters/{cid}/scale", json={"worker_count": 3}, headers=AUTH)
    k.post(cid, "status", status="ACTIVE", status_reason="scaling failed: 413 no", count_workers=True)
    k.post(cid, "status", status="ERROR", status_reason="timeout")
    k.c.delete(f"/clusters/{cid}", headers=AUTH)
    k.c.delete(f"/internal/k8s-engine/clusters/{cid}", headers=IH)
    assert [(e, p.get("change"), p.get("reason")) for e, p in k.events] == [
        ("cluster.create", None, None), ("cluster.update", "active", None), ("cluster.update", "workers", None),
        ("cluster.error", None, "scaling failed: 413 no"), ("cluster.error", None, "timeout"), ("cluster.delete", None, None)]
    assert all(p["cluster_id"] == cid and p["project_id"] == "proj-1" and p["name"] == "c1" for _, p in k.events)
    assert k.events[0][1]["user_id"] == "usr-1" and "user_id" not in k.events[-1][1]
    assert not [t for t in k.peers.secrets if t in str(k.events)]


def test_the_policy_can_keep_the_kubeconfig_from_members(k, monkeypatch, tmp_path):
    f = tmp_path / "policy.yaml"
    f.write_text('"k8s:cluster:kubeconfig": "role:admin"\n')
    monkeypatch.setenv("CLOUDX_POLICY_FILE", str(f))
    cid = old(k, nodes=1)
    assert k.c.get(f"/clusters/{cid}/kubeconfig", headers=AUTH).status_code == 403 and k.c.get(f"/clusters/{cid}", headers=AUTH).status_code == 200
