"""Volumes of a cluster: what the agent's token can do with them, and only with those of its own cluster."""
import json
from types import SimpleNamespace

import pytest
import requests

from .test_agent_api import AUTH, k, user  # noqa: F401, F811

PVC = "pvc-6b1f7f5e-0000-4000-8000-000000000001"


class Store:
    """block-store: volumes by id; `log` has what was asked, with the claims of the caller."""
    def __init__(self):
        self.volumes, self.log, self.refuse = {}, [], {}

    def request(self, method, url, headers=None, json=None, **kw):   # noqa: A002
        path = url.split("/", 3)[3]
        self.log.append((method, path, json, headers or {}))
        parts = path.split("/")
        if (method, parts[-1] if len(parts) > 1 else "") in self.refuse:
            code, why = self.refuse[(method, parts[-1] if len(parts) > 1 else "")]
            return self.answer(code, {"detail": why})
        if method == "POST" and path == "volumes":
            if any(v["name"] == json["name"] for v in self.volumes.values()):
                return self.answer(409, {"detail": "volume already exists"})
            vid = f"vol-{len(self.volumes) + 1}"
            self.volumes[vid] = {"id": vid, "name": json["name"], "size": json["size_gb"], "status": "creating", "attachments": []}
            return self.answer(201, {"id": vid, "size_gb": json["size_gb"], "status": "creating"})
        v = next((v for v in self.volumes.values() if parts[1] in (v["id"], v["name"])), None)
        if not v:
            return self.answer(404, {"detail": "not found"})
        if method == "DELETE":
            v["status"] = "deleting"
        elif parts[2:] == ["attach"]:
            v.update(status="in-use", attachments=[{"server_id": json["server"]}])
        elif parts[2:] == ["detach"]:
            v.update(status="available", attachments=[])
        elif parts[2:] == ["extend"]:
            v.update(size=json["new_size"], status="extending")
        return self.answer(200, v)

    @staticmethod
    def answer(code, body):
        return SimpleNamespace(status_code=code, ok=code < 400, json=lambda: body)

    def did(self, what):
        return [(m, p, b) for m, p, b, _ in self.log if m != "GET" and p.endswith(what)]


class C:
    def __init__(self, k, store):  # noqa: F811
        self.k, self.store = k, store
        self.cid = k.cluster().json()["id"]
        self.token = k.peers.tokens()["agent"]
        for name, role in (("m1", "master"), ("w1", "worker"), ("w2", "worker")):
            k.node(self.cid, name, role)
        self.servers = {n["name"]: n["server_id"] for n in k.internal(self.cid)["nodes"]}

    def ask(self, method, path="", token=None, **body):
        return self.k.c.request(method, f"/internal/k8s-engine/clusters/{self.cid}/volumes{path}", headers={"X-Cluster-Agent": token or self.token}, json=body or None)

    def make(self, name=PVC, **more):
        return self.ask("POST", name=name, **{"size_gb": 5, "claim": "shop/data", **more})

    def ready(self, **more):
        vid = self.make(**more).json()["id"]
        self.store.volumes[vid]["status"] = "available"
        return vid


@pytest.fixture
def c(k, monkeypatch):  # noqa: F811
    store = Store()
    monkeypatch.setenv("BLOCK_STORE_API_URL", "http://store.test:8004")
    monkeypatch.setattr(requests, "request", lambda method, url, **kw: store.request(method.upper(), url, **kw))
    return C(k, store)


def test_a_volume_is_made_once_in_the_project_of_the_cluster(c):
    first = c.make(volume_type="ceph")
    assert first.status_code == 200, first.text
    assert first.json() == {"id": "vol-1", "size_gb": 5, "status": "creating", "node": None}
    assert c.make(volume_type="ceph").json()["id"] == "vol-1" and len(c.store.volumes) == 1
    (method, path, body, headers), *_ = c.store.log
    assert (method, path, body["size_gb"], body["volume_type"]) == ("POST", "volumes", 5, "ceph") and body["name"].endswith(PVC)
    claims = json.loads(headers["X-Caller-Claims"])
    assert (claims["role"], claims["scope_type"], claims["sub"]) == ("member", "project", f"k8s-cluster:{c.cid}")


def test_a_volume_whose_answer_was_lost_is_taken(c):
    name = c.store.volumes[c.make().json()["id"]]["name"]
    from services.k8s_engine.app import main
    with main.SessionLocal() as db:
        db.query(main.K8sVolume).delete()
        db.commit()
    assert c.make().json()["id"] == "vol-1" and [v["name"] for v in c.store.volumes.values()] == [name]


def test_the_same_name_with_another_size_is_refused(c):
    c.make()
    assert c.make(size_gb=6).status_code == 409


def test_a_volume_that_failed_is_made_again(c):
    c.store.volumes[c.make().json()["id"]]["status"] = "error"
    assert c.make().status_code == 502
    assert c.store.did("vol-1") == [("DELETE", "volumes/vol-1", None)]
    del c.store.volumes["vol-1"]
    assert c.make().status_code == 200


def test_the_quota_answer_reaches_the_agent(c):
    c.store.refuse[("POST", "")] = (413, "volume quota exceeded")
    r = c.make()
    assert (r.status_code, r.json()["detail"]) == (413, "volume quota exceeded") and c.ask("GET", "/vol-1").status_code == 404


@pytest.mark.parametrize("bad", [{"name": "../x"}, {"name": ""}, {"size_gb": 0}, {"name": "a" * 129}])
def test_what_cannot_be_a_volume_is_refused(c, bad):
    assert c.make(**bad).status_code == 422 and not c.store.log


def test_attach_goes_to_the_server_of_the_node_and_is_asked_once(c):
    vid = c.ready()
    for _ in range(2):
        assert c.ask("POST", f"/{vid}/attach", node="w1").json()["node"] == "w1"
    assert c.store.did("attach") == [("POST", f"volumes/{vid}/attach", {"server": c.servers["w1"]})]
    assert c.ask("POST", f"/{vid}/attach", node="w2").status_code == 409
    assert c.ask("POST", f"/{vid}/attach", node="other").status_code == 404


def test_a_volume_that_is_not_ready_is_not_attached(c):
    vid = c.make().json()["id"]
    assert c.ask("POST", f"/{vid}/attach", node="w1").status_code == 409 and not c.store.did("attach")


def test_detach_only_takes_it_from_that_node(c):
    vid = c.ready()
    c.ask("POST", f"/{vid}/attach", node="w1")
    assert c.ask("POST", f"/{vid}/detach", node="w2").json()["node"] == "w1" and not c.store.did("detach")
    for _ in range(2):
        assert c.ask("POST", f"/{vid}/detach", node="w1").json()["node"] is None
    assert len(c.store.did("detach")) == 1


def test_a_larger_claim_makes_the_volume_larger_when_nobody_has_it(c):
    vid = c.ready()
    c.ask("POST", f"/{vid}/attach", node="w1")
    assert c.ask("POST", f"/{vid}/extend", size_gb=8).status_code == 409 and not c.store.did("extend")
    c.ask("POST", f"/{vid}/detach", node="w1")
    assert c.ask("POST", f"/{vid}/extend", size_gb=8).json()["size_gb"] == 8
    c.store.volumes[vid]["status"] = "available"
    assert c.ask("POST", f"/{vid}/extend", size_gb=8).status_code == 200
    assert c.store.did("extend") == [("POST", f"volumes/{vid}/extend", {"new_size": 8})]


def test_a_deleted_volume_is_known_until_it_is_gone(c):
    vid = c.ready()
    assert [c.ask("DELETE", f"/{vid}").status_code for _ in range(2)] == [202, 202]
    assert len(c.store.did(vid)) == 1
    del c.store.volumes[vid]
    assert [c.ask("DELETE", f"/{vid}").status_code for _ in range(2)] == [204, 204]


def test_another_cluster_and_another_volume_of_the_project_are_out_of_reach(c):
    vid = c.ready()
    c.store.volumes["mine"] = {"id": "mine", "name": "mine", "size": 1, "status": "available", "attachments": []}
    asked = len(c.store.log)
    for method, path, body in (("GET", "/mine", {}), ("POST", "/mine/attach", {"node": "w1"}), ("POST", "/mine/detach", {"node": "w1"}), ("POST", "/mine/extend", {"size_gb": 9})):
        assert c.ask(method, path, **body).status_code == 404
    assert c.ask("DELETE", "/mine").status_code == 204 and len(c.store.log) == asked and c.store.volumes["mine"]["status"] == "available"
    assert c.ask("GET", f"/{vid}", token="wrong").status_code == 401
    other = c.k.cluster(name="other").json()["id"]
    r = c.k.c.get(f"/internal/k8s-engine/clusters/{other}/volumes/{vid}", headers={"X-Cluster-Agent": c.k.peers.tokens(2)["agent"]})
    assert r.status_code == 404


def test_the_user_sees_the_volumes_of_a_cluster(c):
    vid = c.ready()
    (shown,) = c.k.c.get(f"/clusters/{c.cid}/volumes", headers=AUTH).json()
    assert {f: shown[f] for f in ("id", "name", "claim", "size_gb")} == {"id": vid, "name": PVC, "claim": "shop/data", "size_gb": 5}
    assert c.k.c.get(f"/clusters/{c.cid}/volumes", headers=user("p2")).status_code == 404


def test_volumes_stay_when_a_cluster_goes_unless_they_are_to_go(c):
    vid = c.ready()
    assert c.k.c.delete(f"/clusters/{c.cid}", headers=AUTH).status_code == 202
    assert c.k.internal(c.cid)["drop_volumes"] == []
    assert c.k.c.delete(f"/clusters/{c.cid}?volumes=true", headers=AUTH).status_code == 202
    assert c.k.internal(c.cid)["drop_volumes"] == [vid]
    assert c.make(name="pvc-new").status_code == 409


def test_every_node_of_the_cluster_gets_the_driver_and_nobody_else(c):
    get = lambda **headers: c.k.c.get(f"/internal/k8s-engine/clusters/{c.cid}/csi", headers={name.replace("_", "-"): v for name, v in headers.items()})   # noqa: E731
    tokens = c.k.peers.tokens()
    for headers in ({"X_Cluster_Agent": tokens["agent"]}, {"X_Cluster_Token": tokens["join"]}):
        r = get(**headers)
        assert r.status_code == 200 and "csi.cloudx.io" in r.text
        compile(r.text, "csi.py", "exec")
    for headers in ({}, {"X_Cluster_Token": "wrong"}, {"X_Cluster_Agent": tokens["join"]}, {"X_Cluster_Token": tokens["agent"]}, {"X_Cluster_Token": ""}):
        assert get(**headers).status_code == 401


def test_the_token_of_a_worker_does_not_reach_the_volumes(c):
    vid = c.ready()
    for method, path in (("GET", f"/{vid}"), ("DELETE", f"/{vid}")):
        r = c.k.c.request(method, f"/internal/k8s-engine/clusters/{c.cid}/volumes{path}", headers={"X-Cluster-Token": c.k.peers.tokens()["join"]})
        assert r.status_code == 401
