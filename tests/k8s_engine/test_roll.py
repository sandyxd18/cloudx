"""Clusters with several masters, upgrades and replaced nodes: the real API, worker service and agents around a simulated cluster.

The simulation knows the rules that a mistake would break: etcd needs more than half of its members, a member that was not taken out before
its server went still counts, and no worker may be newer than a master. They are checked after every step."""
from __future__ import annotations

import datetime as real
import json
import re
from types import SimpleNamespace

import pytest
import requests
import yaml
from anyio import from_thread
from services.k8s_engine_worker.app import main as w

from tests.k8s_engine.test_agent import agent
from tests.k8s_engine.test_agent_api import AUTH, CA, k, user  # noqa: F401, F811  (k is a fixture)

V36, V37, V38 = "v1.36.8+k3s1", "v1.37.4+k3s1", "v1.38.0+k3s1"


class World:
    def __init__(self, k, mp, tmp_path):  # noqa: F811
        self.k, self.now, self.vms, self.kube, self.etcd, self.pool = k, real.datetime.utcnow(), {}, {}, set(), {}
        self.agents, self.seq, self.most, self.history = {}, 0, {"master": 0, "worker": 0}, []
        self.leaving = set()   # cordoned
        self.never_joins, self.stuck, self.pvs, self.refuse = set(), set(), {}, None
        self.seen = set()   # what the status was
        self.building = {}   # seconds until compute has made the server with this number
        self.slow = {}   # seconds until the server with this number is a node
        self.lb, self.groups, self.me = None, {}, None
        k.peers.versions = {"img-1": V36, "img-2": V37, "img-3": V38}
        k.peers.images |= {"img-3": "img-3"}
        world = self

        class Clock(real.datetime):
            @classmethod
            def utcnow(cls):
                return world.now

            @classmethod
            def now(cls, tz=None):
                return world.now.replace(tzinfo=tz)
        fake = SimpleNamespace(datetime=Clock, timedelta=real.timedelta, timezone=real.timezone)
        mp.setattr(k.m, "datetime", fake), mp.setattr(w, "datetime", fake)
        mp.setattr(agent, "time", SimpleNamespace(monotonic=lambda: world.now.timestamp()))
        mp.setattr(agent, "socket", SimpleNamespace(gethostname=lambda: world.me))
        mp.setattr(agent, "stay_down", lambda: world.vms[world.me].update(stays_down=True))
        self.pods = []   # as Kubernetes says them; `place` is its scheduler
        mp.setattr(agent, "kubectl", self.kubectl)
        mp.setattr(agent, "kube", self.kube_api)
        mp.setattr(agent.subprocess, "Popen", self.drain)
        mp.setattr(w, "_unanswered", set())
        for name in ("K8S_ENGINE", "LOAD_BALANCER"):
            mp.setenv(f"{name}_API_URL", f"http://{name.lower().replace('_', '-')}.test")
        peers = {m: getattr(requests, m) for m in ("get", "post", "delete")}
        for m in peers:
            mp.setattr(requests, m, lambda url, _m=m, **kw: self.http(_m, url, kw, peers[_m]))

    # --- the other services ---
    def http(self, method, url, kw, peer):
        host, path = re.fullmatch(r"https?://([^/]+)(/.*)", url).groups()
        ok = self.k.peers.answer
        if host == "k8s-engine.test":
            r = getattr(self.k.c, method)(path, headers=kw.get("headers"), **({"json": kw["json"]} if "json" in kw else {}))
            return ok(r.status_code, r.json() if r.content else None)
        if host == "load-balancer.test":
            return self.balancer(method, path, kw.get("json"))
        if path.startswith("/server-groups"):
            if method == "post":
                self.groups[kw["json"]["name"]] = kw["json"]["policy"]
            return ok(200 if method == "post" or path.rsplit("/", 1)[-1] in self.groups else 404, {})
        if path == "/servers":
            return self.boot(kw["json"])
        if path.startswith("/servers/") and method == "get":
            vm = next((v for v in self.vms.values() if v["id"] == path.rsplit("/", 1)[-1]), None)
            return ok(200, {"id": vm["id"], "status": "ACTIVE" if self.now >= vm["born"] else "BUILD"}) if vm else ok(404)
        if path.startswith("/servers/"):
            name = next((n for n, v in self.vms.items() if v["id"] == path.rsplit("/", 1)[-1]), None)
            if name:
                del self.vms[name]
                self.agents.pop(name, None)
                self.history.append(f"-{name}")
                if name in self.kube:
                    self.kube[name]["ready"] = False
            return ok(204 if name else 404)
        if "/security-groups" in path:
            return ok(200, {"id": "sg"})
        return peer(url, **kw)

    def balancer(self, method, path, body):
        ok = self.k.peers.answer
        if path.startswith("/load-balancers?"):
            return ok(200, {"load_balancers": [self.lb] if self.lb else []})
        if path == "/load-balancers":
            self.lb = {"id": "lb-1", "vip_address": "10.0.0.99", "vip_floating_ip": None, "provisioning_status": "ACTIVE"}
            return ok(201, self.lb)
        if path.endswith("/members"):
            if method == "get":
                return ok(200, {"members": [{"id": i, "instance_id": i, "protocol_port": 6443} for i in self.pool]})
            self.pool[body["instance_id"]] = body["address"]
            return ok(201, {})
        if "/members/" in path:
            del self.pool[path.rsplit("/", 1)[-1]]
            return ok(204)
        return ok(200, {"listeners": []}) if method == "get" and "listeners" in path else ok(200, {"pools": []}) if method == "get" else ok(201, {"id": "x"})

    def boot(self, body):
        if self.refuse:
            return SimpleNamespace(status_code=413, json=lambda: {"detail": self.refuse}, raise_for_status=lambda: None)
        self.seq += 1
        files = {f["path"]: f["content"] for f in yaml.safe_load(body["user_data"])["write_files"]}
        role = "master" if "-master-" in body["name"] else "worker"
        assert body["name"] not in self.kube, "K3s refuses another server with the name of a node that it knows"
        assert body.get("server_group") == (w._sg_name(self.cid) if role == "master" and self.masters == 3 else None)
        self.vms[body["name"]] = {"id": f"srv-{self.seq}", "ip": f"10.0.0.{self.seq}", "role": role, "born": self.now + real.timedelta(seconds=self.building.get(self.seq, 0)), "flavor": body["flavor"],
                                  "version": self.k.peers.versions[body["image"]], "k3s": json.loads(files["/etc/rancher/k3s/config.yaml"])}
        self.history.append(f"+{body['name']}")
        return self.k.peers.answer(201, {"id": f"srv-{self.seq}"})

    # --- Kubernetes ---
    def alive(self):
        return {n for n in self.etcd if n in self.vms and not self.vms[n].get("dead")}

    def quorum(self):
        return len(self.alive()) > len(self.etcd) / 2

    def join(self):
        for name, vm in list(self.vms.items()):
            if name in self.kube or vm.get("dead") or (self.now - vm["born"]).total_seconds() < self.slow.get(int(vm["id"][4:]), 60) or name in self.never_joins:
                continue
            if vm["k3s"].get("cluster-init"):
                assert not self.etcd, "two masters begin a cluster"
            else:
                assert vm["k3s"]["server"] == "https://10.0.0.99:6443"
                if not self.quorum() or not any(self.vms[n]["id"] in self.pool for n in self.alive()):
                    continue
            if vm["role"] == "master":
                self.etcd.add(name)
                a = self.agents[name] = agent.Agent({}, self.k.m.AGENT_VERSION)
                a.ask = lambda body: self.k.post(self.cid, "agent/sync", {"X-Cluster-Agent": self.k.peers.tokens()["agent"]}, **body).json()
            self.kube[name] = {"ready": True, "left": False}
            t = self.k.peers.tokens()
            head = {"X-Cluster-Agent": t["agent"]} if vm["role"] == "master" else {"X-Cluster-Token": t["join"]}
            assert self.k.post(self.cid, "ready", head, role=vm["role"], ip=vm["ip"], node_name=name, **({"ca": CA} if vm["role"] == "master" else {})).status_code == 200

    def kube_api(self, method, path, body=None):
        if not self.quorum() or self.me not in self.etcd:
            raise RuntimeError("the API server does not answer")
        assert method == "GET"
        if path.endswith("/persistentvolumes"):
            return {"items": [{"spec": {"nodeAffinity": {"required": {"nodeSelectorTerms": [{"matchExpressions": [
                {"key": "kubernetes.io/hostname", "operator": "In", "values": [n]}]}]}}}} for n, c in self.pvs.items() for _ in range(c)]}
        if path.endswith("/pods"):
            return {"items": self.pods}
        if not path.endswith("/nodes"):
            return {"items": []}
        return {"items": [{"metadata": {"name": n, "annotations": {agent.LEFT: n} if s["left"] else {}, "labels": {"node-role.kubernetes.io/control-plane": "true"} if "-master-" in n else {}},
                           "spec": {}, "status": {"nodeInfo": {"kubeletVersion": s["version"]}, "conditions": [{"type": "Ready", "status": str(s["ready"])}],
                                                  "allocatable": {"cpu": "2", "memory": "4Gi", "pods": "110"}}} for n, s in self.kube.items()
                          if s.setdefault("version", self.vms[n]["version"] if n in self.vms else "")]}

    def place(self):
        """The scheduler: every pod takes a whole processor, and a node has two. What was on a node that is gone waits again."""
        for p in self.pods:
            if p["spec"].get("nodeName") not in self.kube:
                p["spec"].pop("nodeName", None)
        for p in self.pods:
            if "nodeName" not in p["spec"]:
                room = [n for n, s in self.kube.items() if s["ready"] and n not in self.leaving and sum(q["spec"].get("nodeName") == n for q in self.pods) < 2]
                if room:
                    p["spec"]["nodeName"] = room[0]
            p["status"] = {"phase": "Running"} if "nodeName" in p["spec"] else {"phase": "Pending", "conditions": [
                {"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": "0/3 nodes are available: 3 Insufficient cpu."}]}

    def run_pods(self, count):
        self.pods = self.pods[:count] + [{"metadata": {"uid": f"p{i}", "namespace": "d", "name": f"p{i}", "ownerReferences": [{"kind": "ReplicaSet"}]},
                                          "spec": {"containers": [{"resources": {"requests": {"cpu": "1"}}}]}, "status": {}} for i in range(len(self.pods), count)]

    def kubectl(self, *args):
        if not self.quorum() or self.me not in self.etcd:
            raise RuntimeError("the API server does not answer")
        if args[0] == "annotate":
            name = args[2]
            vm = self.vms.get(name)
            assert not vm or vm.get("dead") or vm.get("stays_down"), "K3s would start again and join a second time"
            self.etcd.discard(name)
            self.agents.pop(name, None)
            self.kube[name].update(left=True, ready=False)
        if args[:2] == ("delete", "node"):
            self.etcd.discard(args[2])
            self.kube.pop(args[2], None)
        return ""

    def drain(self, cmd):
        name = cmd[cmd.index("drain") + 1]
        self.leaving.add(name)
        for q in self.pods:
            if q["spec"].get("nodeName") == name:
                del q["spec"]["nodeName"]
        assert name != self.me or self.vms[name]["role"] == "worker"
        since = self.now
        p = SimpleNamespace(returncode=None)

        def poll():
            if name not in self.stuck:
                p.returncode = 0
            elif (self.now - since).total_seconds() > 290:
                p.returncode = 1
            return p.returncode
        p.poll = poll
        return p

    # --- time ---
    def step(self):
        self.now += real.timedelta(seconds=10)
        w.tick()
        self.join()
        self.place()
        for name in sorted(self.agents):
            self.me = name
            if name in self.agents and not self.vms[name].get("dead"):
                try:
                    self.agents[name].step()
                except RuntimeError:
                    pass
        self.check()

    def check(self):
        for role in self.most:
            self.most[role] = max(self.most[role], sum(v["role"] == role for v in self.vms.values()))
        if self.etcd:
            assert self.quorum(), f"etcd {self.etcd} with only {self.alive()}"
        masters = [self.kube[n]["version"] for n in self.etcd if "version" in self.kube[n]]
        workers = [s["version"] for n, s in self.kube.items() if "worker" in n and "version" in s and n in self.vms]
        assert not masters or not workers or max(workers) <= min(masters), "a worker is newer than a master"
        servers = {v["id"] for n, v in self.vms.items() if n in self.etcd}
        assert not self.pool or set(self.pool) & servers, "nobody behind the address of the API"

    def run(self, until="ACTIVE", limit=6000):
        end = self.now + real.timedelta(seconds=limit)
        while self.now < end:
            self.step()
            self.seen.add(self.show()["status"])
            if self.show()["status"] == until:
                for _ in range(6):   # the agents say how it is now, and forget what is gone
                    self.step()
                return self.show()
        raise AssertionError(f"still {self.show()} after {self.history}")

    # --- the user ---
    def make(self, masters=3, workers=2):
        self.masters = masters
        self.cid = self.k.cluster(workers=workers, master_count=masters).json()["id"]
        out = self.run()
        self.history.clear()
        self.most = dict.fromkeys(self.most, 0)
        return out

    def show(self):
        return self.k.c.get(f"/clusters/{self.cid}", headers=AUTH).json()

    def template(self, image, **more):
        return self.k.template(image_id=image, **more).json()["id"]

    def upgrade(self, tpl, **more):
        return self.k.c.post(f"/clusters/{self.cid}/upgrade", json={"template_id": tpl, **more}, headers=AUTH)

    def replace(self, number, role="master", **more):
        return self.k.c.post(f"/clusters/{self.cid}/nodes/{self.name(number, role)}/replace", json=more, headers=AUTH)

    def name(self, number, role="master"):
        return f"c1-{self.cid[-6:]}-{role}-{number}"

    def short(self):
        return [h[0] + h.split("-", 2)[2] if h[0] == "+" else "-" + h.split("-", 3)[3] for h in self.history]

    def versions(self):
        assert set(self.kube) == set(self.vms), "a node object without a server"
        return {n.split("-", 2)[2]: v["version"] for n, v in self.vms.items()}


@pytest.fixture
def x(k, monkeypatch, tmp_path):  # noqa: F811
    with from_thread.start_blocking_portal() as k.c.portal:   # one event loop for the thousands of requests, instead of one for each
        yield World(k, monkeypatch, tmp_path)
        k.c.portal = None


def follow(x, minutes):
    """The numbers of workers that the cluster goes through."""
    seen = []
    for _ in range(minutes * 6):
        x.step()
        if not seen or seen[-1] != x.show()["worker_count"]:
            seen.append(x.show()["worker_count"])
    return seen


def test_the_workers_follow_the_pods(x):
    x.make(masters=1, workers=1)
    r = x.k.c.put(f"/clusters/{x.cid}/autoscaler", json={"min_workers": 1, "max_workers": 4}, headers=AUTH)
    assert r.status_code == 200 and follow(x, 15) == [1]
    x.run_pods(7)   # a master and a worker take four, and the others need two workers more
    assert follow(x, 5) == [1, 3] and x.show()["status"] == "ACTIVE" and all("nodeName" in p["spec"] for p in x.pods)
    assert follow(x, 20) == [3]
    x.run_pods(20)
    assert follow(x, 20) == [3, 4]   # and no more
    x.run_pods(2)
    assert follow(x, 40) == [4, 3, 2, 1] and all("nodeName" in p["spec"] for p in x.pods)
    assert x.show()["status"] == "ACTIVE" and len(x.vms) == 2


def test_a_quota_that_is_used_up_is_not_asked_every_moment(x):
    x.make(masters=1, workers=1)
    x.k.c.put(f"/clusters/{x.cid}/autoscaler", json={"min_workers": 1, "max_workers": 4}, headers=AUTH)
    x.refuse = "Quota exceeded: max_instances"
    x.run_pods(7), x.k.events.clear()
    follow(x, 25)
    assert [kind for kind, _ in x.k.events].count("cluster.error") == 3 and "Quota exceeded" in x.show()["status_reason"]
    x.refuse = None
    assert follow(x, 12)[-1] == 3


def test_three_masters(x):
    out = x.make()
    assert (out["api_address"], out["master_count"], out["status_reason"]) == ("10.0.0.99", 3, "")
    assert set(x.versions()) == {"master-1", "master-2", "master-3", "worker-1", "worker-2"} and len(x.etcd) == 3
    assert set(x.pool) == {v["id"] for v in x.vms.values() if v["role"] == "master"} and list(x.groups.values()) == ["soft-anti-affinity"]
    assert sum(bool(v["k3s"].get("cluster-init")) for v in x.vms.values()) == 1
    config = yaml.safe_load(x.k.c.get(f"/clusters/{x.cid}/kubeconfig", headers=AUTH).json()["kubeconfig"])
    assert config["clusters"][0]["cluster"]["server"] == "https://10.0.0.99:6443"


def test_slow_servers_have_their_full_time(x):
    """The first master and the nodes after it are two steps, each with READY_TIMEOUT."""
    x.slow = dict.fromkeys(range(1, 9), 700)
    x.make()
    assert x.seen == {"CREATING", "ACTIVE"} and len(x.etcd) == 3


def test_the_time_that_compute_needs_does_not_count(x):
    """The first volume of a new image is a copy of the image: that took 12 of the 15 minutes in the lab."""
    x.building = {1: 2000, 3: 1500}
    x.slow = {1: 800, 3: 800}
    x.make()
    x.building = {6: 1000}   # the first one of the upgrade
    x.upgrade(x.template("img-2"))
    x.run()
    assert x.seen == {"CREATING", "ACTIVE", "UPGRADING"} and x.show()["status_reason"] in (None, "") and set(x.versions().values()) == {V37}


def test_an_old_node_has_its_full_time_to_go(x):
    """Its time began when the new server was asked for, so little was left when that one was slow."""
    x.make(workers=1)
    x.slow, x.stuck = dict.fromkeys(range(5, 12), 800), set(x.vms)
    x.upgrade(x.template("img-2"))
    x.run()
    assert x.show()["status_reason"] in (None, "") and set(x.versions().values()) == {V37}


def test_a_first_master_that_comes_too_late_gets_the_others_after_all(x):
    x.slow = {1: 1000}
    cid = x.k.cluster(workers=2, master_count=3).json()["id"]
    x.cid, x.masters = cid, 3
    x.run("ERROR")
    x.run()
    assert len(x.etcd) == 3 and len(x.vms) == 5


def test_an_upgrade_replaces_every_node_one_at_a_time(x):
    x.make()
    tpl = x.template("img-2", worker_flavor="m1.medium")
    r = x.upgrade(tpl)
    assert r.status_code == 202 and (r.json()["status"], r.json()["next_template_id"]) == ("UPGRADING", tpl)
    assert x.k.c.get(f"/clusters/{x.cid}/kubeconfig", headers=AUTH).status_code == 200   # it works all the time
    out = x.run()
    assert (out["template_id"], out["next_template_id"], out["status_reason"]) == (tpl, None, "")
    assert x.versions() == dict.fromkeys(("master-4", "master-5", "master-6", "worker-3", "worker-4"), V37)
    assert x.short() == ["+master-4", "-master-1", "+master-5", "-master-2", "+master-6", "-master-3", "+worker-3", "-worker-1", "+worker-4", "-worker-2"]
    assert x.most == {"master": 4, "worker": 3} and len(x.etcd) == 3 and {v["flavor"] for v in x.vms.values()} == {"m1.medium"}
    assert set(x.pool) == {v["id"] for v in x.vms.values() if v["role"] == "master"}


def test_an_upgrade_of_a_cluster_with_one_master(x):
    x.make(masters=1, workers=1)
    x.upgrade(x.template("img-2"))
    x.run()
    assert x.versions() == {"master-2": V37, "worker-2": V37} and x.short() == ["+master-2", "-master-1", "+worker-2", "-worker-1"] and x.groups == {}


def test_a_master_that_never_comes_ends_the_upgrade_and_it_can_go_on_later(x):
    x.make()
    tpl = x.template("img-2")
    first = x.show()["template_id"]
    x.never_joins.add(x.name(5))
    x.upgrade(tpl)
    out = x.run()
    assert out["status_reason"] == "upgrade failed: timeout waiting for nodes" and (out["template_id"], out["next_template_id"]) == (first, tpl)
    assert x.versions() == {"master-2": V36, "master-3": V36, "master-4": V37, "worker-1": V36, "worker-2": V36}
    x.k.c.post(f"/clusters/{x.cid}/scale", json={"worker_count": 3}, headers=AUTH)   # not newer than the masters: `check`
    x.run()
    assert x.versions()["worker-3"] == V36
    assert x.k.c.delete(f"/cluster-templates/{tpl}", headers=AUTH).status_code == 409
    assert x.upgrade(tpl).status_code == 202
    assert x.run()["status_reason"] == "" and set(x.versions().values()) == {V37} and len(x.etcd) == 3


def test_a_drain_that_does_not_end_does_not_stop_an_upgrade(x):
    x.make()
    x.stuck |= {x.name(1), x.name(1, "worker")}
    x.upgrade(x.template("img-2"))
    assert x.run()["status_reason"] == "" and set(x.versions().values()) == {V37}


def test_a_dead_master_goes_before_the_new_one_comes(x):
    x.make()
    x.vms[x.name(2)]["dead"] = True
    x.kube[x.name(2)]["ready"] = False
    [x.step() for _ in range(6)]
    assert x.upgrade(x.template("img-2")).status_code == 409   # first this
    assert x.replace(1).status_code == 409   # with one dead, the two others have to stay
    assert x.replace(2).status_code == 202 and x.show()["status"] == "REPLACING"
    assert x.run()["status_reason"] == ""
    assert x.short() == ["-master-2", "+master-4"] and x.versions() == dict.fromkeys(("master-1", "master-3", "master-4", "worker-1", "worker-2"), V36)


def test_a_broken_worker_is_replaced_although_another_is_broken_too(x):
    x.make(masters=1)
    for i in (1, 2):
        x.vms[x.name(i, "worker")]["dead"], x.kube[x.name(i, "worker")]["ready"] = True, False
    [x.step() for _ in range(6)]
    assert x.replace(1, "worker").status_code == 202
    x.run()
    assert x.short() == ["+worker-3", "-worker-1"] and x.show()["worker_count"] == 2


def test_what_is_refused_leaves_the_cluster_as_it_was(x):
    x.make(masters=1, workers=1)
    x.refuse = "Quota exceeded: max_instances"
    x.upgrade(x.template("img-2"))
    assert "upgrade failed: 413 Quota exceeded" in x.run()["status_reason"] and x.short() == []
    x.refuse = None
    assert x.replace(1, "worker").status_code == 202
    x.run()
    assert x.versions() == {"master-1": V36, "worker-2": V36}


def test_which_upgrades_are_refused(x):
    x.make(masters=1, workers=1)
    k8s = x.k
    same = x.show()["template_id"]
    k8s.peers.images |= {"plain": "img-0", "img-0": "img-0"}
    for tpl, code, why in ((same, 409, "already"), (x.template("img-3"), 409, "from 1.36 to 1.37 first"), (x.template("plain"), 409, "k3s_version"), ("tpl-nope", 400, "template")):
        r = x.upgrade(tpl)
        assert r.status_code == code and why in r.json()["detail"], r.json()
    k8s.peers.versions["img-2"] = "v1.36.1+k3s1"
    assert "older" in x.upgrade(x.template("img-2")).json()["detail"]
    good = k8s.peers.versions["img-2"] = V37
    tpl = x.template("img-2")
    assert good and k8s.c.post(f"/clusters/{x.cid}/upgrade", json={"template_id": tpl}, headers=user("proj-2")).status_code in (400, 404)
    with k8s.m.SessionLocal() as db:
        db.get(k8s.m.K8sCluster, x.cid).lb_id = None
        db.commit()
    assert "make a new cluster" in x.upgrade(tpl).json()["detail"] and x.replace(1).status_code == 409
    assert x.show()["status"] == "ACTIVE" and x.short() == []


def test_volumes_on_the_disk_of_a_node_are_not_lost_by_surprise(x):
    x.make(masters=1, workers=2)
    x.pvs = {x.name(1, "worker"): 2}
    [x.step() for _ in range(4)]
    tpl = x.template("img-2")
    r = x.upgrade(tpl)
    assert r.status_code == 409 and x.name(1, "worker") in r.json()["detail"] and x.name(2, "worker") not in r.json()["detail"]
    assert x.replace(1, "worker").status_code == 409 and x.replace(2, "worker").status_code == 202
    x.run()
    assert x.replace(1, "worker", delete_local_volumes=True).status_code == 202


def test_the_only_master_is_replaced_only_while_it_works(x):
    x.make(masters=1, workers=0)
    assert x.replace(9).status_code == 404 and x.replace(1).status_code == 202
    x.run()
    assert x.versions() == {"master-2": V36}
    x.vms[x.name(2)]["dead"] = True
    x.now += real.timedelta(minutes=5)
    assert x.replace(2).status_code == 409   # nobody says how it is


def test_a_cluster_is_deleted_in_the_middle_of_an_upgrade(x):
    x.make()
    x.upgrade(x.template("img-2"))
    [x.step() for _ in range(30)]
    assert len(x.vms) == 6
    x.k.c.delete(f"/clusters/{x.cid}", headers=AUTH)
    w.tick()
    assert x.vms == {} and x.k.c.get("/clusters", headers=AUTH).json() == []
