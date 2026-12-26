from __future__ import annotations

import importlib
import os

import pytest
from fastapi.testclient import TestClient
from jose import jwt

AUTH = {"Authorization": "Bearer " + jwt.encode(
    {"project_id": "proj-1", "role": "member", "user_id": "usr-1"}, os.environ["AUTH_SECRET_KEY"], algorithm="HS256")}
IH = {"X-Internal-Token": "t" * 32}


@pytest.fixture
def ctx(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'k.sqlite'}")
    monkeypatch.setenv("INTERNAL_TOKEN", "t" * 32)
    import services.k8s_engine.app.main as m
    m = importlib.reload(m)
    m.Base.metadata.create_all(bind=m.engine)
    c = TestClient(m.app)
    tpl = c.post("/cluster-templates", json={"name": "t", "image_id": "img-1"}, headers=AUTH).json()["id"]
    cid = c.post("/clusters", json={"name": "c1", "template_id": tpl, "worker_count": 1, "network_id": "n1"}, headers=AUTH).json()["id"]
    return c, m, cid


def node(c, cid, role, sid):
    return c.post(f"/internal/k8s-engine/clusters/{cid}/nodes", json={"server_id": sid, "role": role}, headers=IH)


def test_internal_requires_token(ctx):
    c, _, cid = ctx
    for method, url in [("get", "/internal/k8s-engine/clusters"), ("post", f"/internal/k8s-engine/clusters/{cid}/ready"),
                        ("post", f"/internal/k8s-engine/clusters/{cid}/status"), ("delete", f"/internal/k8s-engine/clusters/{cid}")]:
        assert getattr(c, method)(url).status_code in (401, 403, 422), url
    assert c.post(f"/internal/k8s-engine/clusters/{cid}/ready", json={"role": "master", "ip": "10.0.0.5"}).status_code in (401, 403)


def test_user_api_never_leaks_tokens(ctx):
    c, _, cid = ctx
    for r in (c.get("/clusters", headers=AUTH).json()[0], c.get(f"/clusters/{cid}", headers=AUTH).json()):
        assert "join_token" not in r and "admin_token" not in r
    assert "join_token" in c.get("/internal/k8s-engine/clusters", headers=IH).json()[0]


def test_ready_callback_as_vm_sends_it(ctx):
    c, _, cid = ctx
    assert node(c, cid, "master", "srv-m").status_code == 201
    r = c.post(f"/internal/k8s-engine/clusters/{cid}/ready", json={"role": "master", "ip": "10.0.0.50", "node_name": "m"}, headers=IH)
    assert r.status_code == 200
    again = c.post(f"/internal/k8s-engine/clusters/{cid}/ready", json={"role": "master", "ip": "10.0.0.50"}, headers=IH)
    assert again.status_code == 200  # idempotent
    got = c.get("/internal/k8s-engine/clusters", headers=IH).json()[0]
    assert got["master_ip"] == "10.0.0.50" and [n["ready"] for n in got["nodes"]] == [True]


def cluster_token(c, cid):
    return {"X-Cluster-Token": next(x["join_token"] for x in c.get("/internal/k8s-engine/clusters", headers=IH).json() if x["id"] == cid)}


def test_ready_accepts_the_clusters_own_token(ctx):
    c, _, cid = ctx
    node(c, cid, "master", "srv-m")
    r = c.post(f"/internal/k8s-engine/clusters/{cid}/ready", json={"role": "master", "ip": "10.0.0.50"}, headers=cluster_token(c, cid))
    assert r.status_code == 200
    assert c.get("/internal/k8s-engine/clusters", headers=IH).json()[0]["master_ip"] == "10.0.0.50"


def test_ready_rejects_the_token_of_another_cluster(ctx):
    c, _, cid = ctx
    other = c.post("/clusters", json={"name": "c2", "template_id": c.get("/cluster-templates", headers=AUTH).json()[0]["id"],
                                      "worker_count": 1, "network_id": "n1"}, headers=AUTH).json()["id"]
    node(c, cid, "master", "srv-m")
    r = c.post(f"/internal/k8s-engine/clusters/{cid}/ready", json={"role": "master", "ip": "10.0.0.50"}, headers=cluster_token(c, other))
    assert r.status_code == 401
    assert c.get("/internal/k8s-engine/clusters", headers=IH).json()[0]["master_ip"] in (None, "")


@pytest.mark.parametrize("headers", [{}, {"X-Cluster-Token": "wrong-token-value"}, {"X-Cluster-Token": ""}, {"X-Internal-Token": "x" * 32}])
def test_ready_rejects_a_missing_or_wrong_token(ctx, headers):
    c, _, cid = ctx
    assert c.post(f"/internal/k8s-engine/clusters/{cid}/ready", json={"role": "master", "ip": "10.0.0.5"}, headers=headers).status_code == 401
    assert c.post("/internal/k8s-engine/clusters/cls-nope/ready", json={"role": "master", "ip": "10.0.0.5"}, headers=headers).status_code == 401


def test_ready_without_a_configured_internal_token_needs_the_cluster_token(ctx, monkeypatch):
    c, _, cid = ctx
    monkeypatch.delenv("INTERNAL_TOKEN")
    assert c.post(f"/internal/k8s-engine/clusters/{cid}/ready", json={"role": "master", "ip": "10.0.0.5"}).status_code == 401
    assert c.post(f"/internal/k8s-engine/clusters/{cid}/ready", json={"role": "master", "ip": "10.0.0.5"},
                  headers={"X-Cluster-Token": ""}).status_code == 401


def test_ready_unknown_cluster_or_node_is_404(ctx):
    c, _, cid = ctx
    assert c.post("/internal/k8s-engine/clusters/cls-nope/ready", json={"role": "master", "ip": "10.0.0.5"}, headers=IH).status_code == 404
    assert c.post(f"/internal/k8s-engine/clusters/{cid}/ready", json={"role": "worker", "ip": "10.0.0.6"}, headers=IH).status_code == 404


def test_two_workers_become_ready_one_each(ctx):
    c, _, cid = ctx
    node(c, cid, "worker", "w1"); node(c, cid, "worker", "w2")
    for ip in ("10.0.0.6", "10.0.0.7"):
        assert c.post(f"/internal/k8s-engine/clusters/{cid}/ready", json={"role": "worker", "ip": ip}, headers=IH).status_code == 200
    nodes = c.get("/internal/k8s-engine/clusters", headers=IH).json()[0]["nodes"]
    assert sorted(n["ip"] for n in nodes) == ["10.0.0.6", "10.0.0.7"] and all(n["ready"] for n in nodes)


def test_delete_node(ctx):
    c, _, cid = ctx
    nid = node(c, cid, "worker", "w1").json()["id"]
    url = f"/internal/k8s-engine/clusters/{cid}/nodes/{nid}"
    assert c.delete(url).status_code in (401, 403)
    assert c.delete(f"/internal/k8s-engine/clusters/cls-other/nodes/{nid}", headers=IH).status_code == 404
    assert c.delete(url, headers=IH).status_code == 204
    assert c.get("/internal/k8s-engine/clusters", headers=IH).json()[0]["nodes"] == []
    assert c.delete(url, headers=IH).status_code == 404


def test_kubeconfig_needs_active_and_master_ip(ctx):
    c, _, cid = ctx
    assert c.get(f"/clusters/{cid}/kubeconfig", headers=AUTH).status_code == 409
    c.post(f"/internal/k8s-engine/clusters/{cid}/status", json={"status": "ACTIVE"}, headers=IH)
    assert c.get(f"/clusters/{cid}/kubeconfig", headers=AUTH).status_code == 409  # no master_ip yet
    c.post(f"/internal/k8s-engine/clusters/{cid}/status", json={"master_ip": "10.0.0.50"}, headers=IH)
    kc = c.get(f"/clusters/{cid}/kubeconfig", headers=AUTH).json()["kubeconfig"]
    tok = c.get("/internal/k8s-engine/clusters", headers=IH).json()[0]["admin_token"]
    assert "server: https://10.0.0.50:6443" in kc and f"token: {tok}" in kc


def test_kubeconfig_refused_until_active_even_with_master_ip(ctx):
    c, _, cid = ctx
    c.post(f"/internal/k8s-engine/clusters/{cid}/status", json={"master_ip": "10.0.0.50"}, headers=IH)
    assert c.get(f"/clusters/{cid}/kubeconfig", headers=AUTH).status_code == 409
    c.post(f"/internal/k8s-engine/clusters/{cid}/status", json={"status": "DELETING"}, headers=IH)
    assert c.get(f"/clusters/{cid}/kubeconfig", headers=AUTH).status_code == 409


def test_scale_and_delete_state_machine(ctx):
    c, _, cid = ctx
    assert c.post(f"/clusters/{cid}/scale", json={"worker_count": 3}, headers=AUTH).status_code == 409
    c.post(f"/internal/k8s-engine/clusters/{cid}/status", json={"status": "ACTIVE"}, headers=IH)
    r = c.post(f"/clusters/{cid}/scale", json={"worker_count": 3}, headers=AUTH)
    assert r.status_code == 200 and r.json()["status"] == "SCALING" and r.json()["worker_count"] == 3
    assert c.delete(f"/clusters/{cid}", headers=AUTH).status_code == 202
    assert c.get(f"/clusters/{cid}", headers=AUTH).json()["status"] == "DELETING"
    assert c.delete(f"/internal/k8s-engine/clusters/{cid}", headers=IH).status_code == 204
    assert c.get(f"/clusters/{cid}", headers=AUTH).status_code == 404

def test_delete_cluster_removes_nodes_first_with_foreign_keys_enforced(ctx):
    """SQLite ignores FKs by default; Postgres does not. Delete order must be nodes, then cluster."""
    from sqlalchemy import event
    c, m, cid = ctx
    event.listen(m.engine, "connect", lambda con, _: con.execute("PRAGMA foreign_keys=ON"))
    m.engine.dispose()
    node(c, cid, "master", "srv-m"); node(c, cid, "worker", "srv-w")
    assert c.delete(f"/internal/k8s-engine/clusters/{cid}", headers=IH).status_code == 204
    assert c.get("/internal/k8s-engine/clusters", headers=IH).json() == []


def set_status(c, cid, **body):
    return c.post(f"/internal/k8s-engine/clusters/{cid}/status", json=body, headers=IH)


def test_the_worker_does_not_take_a_delete_back(ctx):
    c, _, cid = ctx
    assert c.delete(f"/clusters/{cid}", headers=AUTH).status_code == 202
    for status in ("ACTIVE", "ERROR"):
        assert set_status(c, cid, status=status, status_reason="x").status_code == 200
        assert c.get(f"/clusters/{cid}", headers=AUTH).json()["status"] == "DELETING"


def test_a_failed_scale_counts_the_workers_that_are_there(ctx):
    c, _, cid = ctx
    set_status(c, cid, status="ACTIVE")
    node(c, cid, "master", "srv-m"), node(c, cid, "worker", "srv-w")
    assert c.post(f"/clusters/{cid}/scale", json={"worker_count": 5}, headers=AUTH).status_code == 200
    set_status(c, cid, status="ACTIVE", status_reason="scaling failed: no", count_workers=True)
    got = c.get(f"/clusters/{cid}", headers=AUTH).json()
    assert (got["status"], got["worker_count"], got["status_reason"]) == ("ACTIVE", 1, "scaling failed: no")
    assert c.post(f"/clusters/{cid}/scale", json={"worker_count": 0}, headers=AUTH).json()["status_reason"] is None


@pytest.mark.parametrize("count", [-1, 101])
def test_the_number_of_workers(ctx, count):
    c, _, cid = ctx
    set_status(c, cid, status="ACTIVE")
    assert c.post(f"/clusters/{cid}/scale", json={"worker_count": count}, headers=AUTH).status_code == 422
    tpl = c.get("/cluster-templates", headers=AUTH).json()[0]["id"]
    assert c.post("/clusters", json={"name": "c", "template_id": tpl, "worker_count": count, "network_id": "n1"}, headers=AUTH).status_code == 422


def test_a_template_that_is_used_stays(ctx):
    c, _, cid = ctx
    tpl = c.get("/cluster-templates", headers=AUTH).json()[0]["id"]
    assert c.delete(f"/cluster-templates/{tpl}", headers=AUTH).status_code == 409
    c.delete(f"/internal/k8s-engine/clusters/{cid}", headers=IH)
    assert c.delete(f"/cluster-templates/{tpl}", headers=AUTH).status_code == 204


def make(c, headers=AUTH, **body):
    tpl = c.get("/cluster-templates", headers=AUTH).json()[0]["id"]
    return c.post("/clusters", json={"name": "c9", "template_id": tpl, "network_id": "n1", **body}, headers=headers)


@pytest.mark.parametrize("name", ["My Cluster", "a_b", "-a", "a-", "", "a" * 41, "a\nb"])
def test_a_name_that_no_node_can_have_is_refused(ctx, name):
    assert make(ctx[0], name=name).status_code == 422


@pytest.mark.parametrize("name", ["a", "web-1", "a" * 40])
def test_names_that_nodes_can_have(ctx, name):
    assert make(ctx[0], name=name).status_code == 201


@pytest.mark.parametrize("masters, code", [(1, 201), (None, 201), (0, 422), (3, 422)])
def test_one_master_is_made_so_no_other_number_is_accepted(ctx, masters, code):
    r = make(ctx[0], master_count=masters)
    assert r.status_code == code
    assert code != 201 or r.json()["master_count"] == 1


def test_the_template_of_another_project_does_not_exist(ctx):
    other = {"Authorization": "Bearer " + jwt.encode({"project_id": "proj-2", "role": "member", "user_id": "u2"}, os.environ["AUTH_SECRET_KEY"], algorithm="HS256")}
    r = make(ctx[0], headers=other)
    assert r.status_code == 400 and r.json()["detail"] == "Invalid template_id"


def internal(c, cid):
    return next(x for x in c.get("/internal/k8s-engine/clusters", headers=IH).json() if x["id"] == cid)


def test_the_number_of_a_worker_is_never_used_again(ctx):
    c, _, cid = ctx
    assert internal(c, cid)["worker_serial"] == 0
    for number in (1, 2):
        c.post(f"/internal/k8s-engine/clusters/{cid}/nodes", json={"server_id": f"w{number}", "role": "worker", "number": number}, headers=IH)
    assert internal(c, cid)["worker_serial"] == 2
    c.delete(f"/internal/k8s-engine/clusters/{cid}/nodes/{internal(c, cid)['nodes'][-1]['id']}", headers=IH)
    assert internal(c, cid)["worker_serial"] == 2
    node(c, cid, "worker", "w-of-an-older-worker-service")
    assert internal(c, cid)["worker_serial"] == 3
    node(c, cid, "master", "m")
    assert internal(c, cid)["worker_serial"] == 3


def test_nodes_come_in_the_order_they_were_made(ctx):
    c, m, cid = ctx
    for s in ("w1", "w2", "w3"):
        node(c, cid, "worker", s)
    with m.SessionLocal() as db:   # w2 is the oldest, w3 is of a release that did not note the time
        at = {"w1": m.datetime.datetime(2026, 1, 2), "w2": m.datetime.datetime(2026, 1, 1), "w3": None}
        for x in db.scalars(m.select(m.K8sNode)):
            x.created_at = at[x.server_id]
        db.commit()
    assert [x["server_id"] for x in internal(c, cid)["nodes"]] == ["w3", "w2", "w1"]


def status(c, cid, **body):
    assert c.post(f"/internal/k8s-engine/clusters/{cid}/status", json=body, headers=IH).status_code == 200


def test_a_scale_has_a_start(ctx):
    c, _, cid = ctx
    assert internal(c, cid)["scaling_since"] is None
    status(c, cid, status="ACTIVE")
    c.post(f"/clusters/{cid}/scale", json={"worker_count": 3}, headers=AUTH)
    first = internal(c, cid)["scaling_since"]
    assert first
    status(c, cid, status="ACTIVE")
    assert internal(c, cid)["scaling_since"] is None
    status(c, cid, status="SCALING")   # a cluster that goes on after its timeout
    assert internal(c, cid)["scaling_since"] > first
