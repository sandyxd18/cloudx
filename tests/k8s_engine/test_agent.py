"""The program that runs on the master."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location("agent", Path(__file__).parents[2] / "services/k8s_engine/app/agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class World:
    def __init__(self, mp):
        self.kube, self.popen, self.sent, self.todo = [], [], [], {"version": "v1", "drain": [], "masters": [], "leave": [], "forget": []}
        self.rc, self.pvs, self.left, self.voter, self.clock = None, [], {}, "True", 1000.0
        mp.setattr(agent.time, "monotonic", lambda: self.clock)
        mp.setattr(agent.socket, "gethostname", lambda: "N1")
        self.a = agent.Agent({"url": "http://x", "token": "t"}, "v1")
        self.a.ask = lambda body: self.sent.append(body) or self.todo
        mp.setattr(agent, "kubectl", lambda *args: self.kube.append(args))
        mp.setattr(agent, "kube", self.api)
        self.services, self.slices, self.pods, self.budgets, self.machines, self.said = [], {}, [], [], [], []
        self.attached = []   # names of nodes
        mp.setattr(agent.subprocess, "Popen", lambda cmd: self.popen.append(cmd) or SimpleNamespace(poll=lambda: self.rc, returncode=self.rc) if self.rc is None else self.done(cmd))

    def done(self, cmd):
        self.popen.append(cmd)
        return SimpleNamespace(poll=lambda: self.rc, returncode=self.rc)

    def api(self, method, path, body=None):
        if method != "GET":
            self.said.append((method, path, body))
            return {}
        path, _, query = path.partition("?")
        found = {"/api/v1/persistentvolumes": self.pvs, "/api/v1/services": self.services, "/api/v1/pods": self.pods, "/apis/policy/v1/poddisruptionbudgets": self.budgets,
                 "/apis/storage.k8s.io/v1/volumeattachments": [{"spec": {"nodeName": n}} for n in self.attached]}
        if path.endswith("/endpointslices"):
            return {"items": self.slices[query]}
        return {"items": found[path] if path in found else self.machines or [
            {"metadata": {"name": "n1", "annotations": self.left}, "status": {"nodeInfo": {"kubeletVersion": "v1.30"}, "conditions": [
                {"type": "MemoryPressure", "status": "False"}, {"type": "Ready", "status": "True"}, {"type": "EtcdIsVoter", "status": self.voter}]}},
            {"metadata": {"name": "n2"}, "status": {"nodeInfo": {"kubeletVersion": "v1.30"}, "conditions": [{"type": "Ready", "status": "Unknown"}]}}]}


@pytest.fixture
def w(monkeypatch):
    return World(monkeypatch)


def test_it_says_how_the_nodes_are(w):
    assert w.a.step() is True
    assert w.sent == [{"node": "n1", "nodes": [{"name": "n1", "ready": True, "version": "v1.30", "volumes": 0}, {"name": "n2", "ready": False, "version": "v1.30", "volumes": 0}], "emptied": [], "drained": [], "services": []}]


def test_a_master_without_a_vote_is_not_ready(w):
    w.voter = "False"
    w.a.step()
    assert w.sent[0]["nodes"][0]["ready"] is False


def test_it_counts_the_volumes_on_the_disk_of_a_node(w):
    on = lambda key, name: {"spec": {"nodeAffinity": {"required": {"nodeSelectorTerms": [{"matchExpressions": [{"key": key, "operator": "In", "values": [name]}]}]}}}}   # noqa: E731
    w.pvs = [on("kubernetes.io/hostname", "n2"), on("kubernetes.io/hostname", "n2"), on("topology.kubernetes.io/zone", "n1"), {"spec": {}}]
    w.a.step()
    assert [n["volumes"] for n in w.sent[0]["nodes"]] == [0, 2]


def annotated(w):
    return [c for c in w.kube if c[0] == "annotate"]


@pytest.mark.parametrize("rc", [0, 1])
def test_a_master_leaves_etcd_after_its_drain_and_only_then_it_is_done(w, rc):
    """Also when the drain did not work out: it had its time."""
    w.todo["drain"] = w.todo["masters"] = ["n1"]
    w.rc = rc
    w.a.step(), w.a.step()
    assert len(w.popen) == 1 and (w.sent[-1]["emptied"], w.sent[-1]["drained"]) == (["n1"], [])
    w.todo |= {"drain": [], "masters": [], "leave": ["n1"]}
    w.a.step(), w.a.step()
    assert not annotated(w) and (w.sent[-1]["emptied"], w.sent[-1]["drained"]) == ([], [])
    w.clock += 31   # its own agent has heard by now that K3s must not start again
    w.a.step()
    assert annotated(w) == [("annotate", "node", "n1", "etcd.k3s.cattle.io/remove=true", "--overwrite")] and w.sent[-1]["drained"] == []
    w.left = {"etcd.k3s.cattle.io/removed-node-name": "n1-abc"}
    w.a.step()
    assert w.sent[-1]["drained"] == ["n1"] and len(annotated(w)) == 1


def test_k3s_does_not_come_back_on_a_master_that_goes(w, monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(agent, "STAY_DOWN", str(tmp_path / "k3s.service.d" / "leaving.conf"))
    monkeypatch.setattr(agent.subprocess, "run", lambda cmd, **k: ran.append(cmd))
    w.a.step()
    assert ran == []
    w.todo["leaving"] = True
    w.a.step(), w.a.step()
    assert ran == [["systemctl", "daemon-reload"]] and (tmp_path / "k3s.service.d" / "leaving.conf").read_text() == "[Service]\nRestart=no\n"


def test_a_master_that_goes_hears_it_although_its_api_server_is_down(w, monkeypatch):
    down = []
    monkeypatch.setattr(agent, "stay_down", lambda: down.append(1))
    monkeypatch.setattr(agent, "kube", lambda *a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        w.a.step()
    w.todo["leaving"] = True
    with pytest.raises(ZeroDivisionError):
        w.a.step()
    assert w.sent == [{"node": "n1", "nodes": None}] * 2 and down == [1]


def test_a_drain_runs_once_and_is_told_until_it_is_known(w):
    w.todo["drain"] = ["n2"]
    w.rc = 0
    w.a.step()
    (cmd,) = w.popen
    assert "--skip-wait-for-delete-timeout=30" in cmd, "a dead node never says that a pod has stopped"
    assert cmd[2:4] == ["drain", "n2"] and "--ignore-daemonsets" in cmd and "--force" in cmd
    w.a.step()
    assert len(w.popen) == 1 and w.sent[-1]["drained"] == ["n2"]
    w.todo["drain"] = []
    w.a.step(), w.a.step()
    assert w.sent[-1]["drained"] == []


GONE = ("taint", "node", "n2", "node.kubernetes.io/out-of-service=nodeshutdown:NoExecute", "--overwrite")
DELETE = ("delete", "node", "n2", "--ignore-not-found", "--wait=false")


def test_volumes_leave_a_node_whose_server_is_gone_before_its_object_does(w):
    """Without the taint Kubernetes keeps them six more minutes: the node might still write."""
    w.todo["forget"], w.attached = ["n2"], ["n1", "n2"]
    w.a.step(), w.a.step()
    assert w.kube == [GONE]
    w.attached = ["n1"]
    w.a.step()
    assert w.kube == [GONE, DELETE]


def test_a_node_whose_volumes_do_not_leave_goes_after_two_minutes(w):
    w.todo["forget"], w.attached = ["n2"], ["n2"]
    w.a.step()
    w.clock += 121
    w.a.step()
    assert w.kube == [GONE, DELETE]
    w.todo["forget"] = []
    w.a.step()
    assert not w.a.going


def test_a_drain_that_fails_is_tried_again(w):
    w.todo["drain"], w.rc = ["n2"], 1
    w.a.step(), w.a.step()
    assert len(w.popen) == 2 and w.sent[-1]["drained"] == []


def test_a_drain_that_goes_on_is_not_started_twice_and_not_cut_off_by_a_new_version(w):
    w.todo["drain"] = ["n2"]
    w.a.step(), w.a.step()
    assert len(w.popen) == 1
    w.todo = {**w.todo, "version": "v2"}
    assert w.a.step() is True
    w.a.drains.clear()
    assert w.a.step() is False


def test_a_node_whose_server_is_gone_is_deleted(w):
    w.todo["forget"] = ["n2"]
    w.a.step()
    assert w.kube[-1][:3] == ("delete", "node", "n2")


# --- services of the type LoadBalancer ---

def service(name="web", uid="u1", kind="LoadBalancer", **spec):
    return {"metadata": {"uid": uid, "namespace": "shop", "name": name, "creationTimestamp": "2026-12-29T00:00:00Z", "annotations": spec.pop("annotations", {})},
            "spec": {"type": kind, "ports": [{"protocol": "TCP", "port": 80, "nodePort": 30080}], **spec}, "status": spec.pop("status", {"loadBalancer": {}})}


def test_it_says_which_services_want_a_load_balancer(w):
    w.services = [service(), service("inner", "u2", "ClusterIP"), service("other", "u3", loadBalancerClass="example.com/x"),
                  service("dns", "u4", ports=[{"protocol": "UDP", "port": 53, "nodePort": 30053}, {"protocol": "TCP", "port": 53}], sessionAffinity="ClientIP",
                          loadBalancerSourceRanges=["10.0.0.0/8"], annotations={"cloudx.io/floating-network": "public"})]
    w.a.step()
    assert w.sent[0]["services"] == [
        {"uid": "u1", "namespace": "shop", "name": "web", "ports": [["TCP", 80, 30080]], "sources": [], "sticky": False, "floating_network": None, "on": None},
        {"uid": "u4", "namespace": "shop", "name": "dns", "ports": [["UDP", 53, 30053], ["TCP", 53, 0]], "sources": ["10.0.0.0/8"], "sticky": True, "floating_network": "public", "on": None}]


def test_a_service_that_keeps_the_address_of_the_client_goes_to_the_nodes_with_its_pods(w):
    w.services = [service(externalTrafficPolicy="Local")]
    up = lambda node, **c: {"nodeName": node, "conditions": c}   # noqa: E731
    w.slices["labelSelector=kubernetes.io%2Fservice-name%3Dweb"] = [{"endpoints": [up("n2", ready=True), up("n1", ready=False)]}, {"endpoints": [up("n2"), {"conditions": {}}]}, {"endpoints": None}]
    w.a.step()
    assert w.sent[0]["services"][0]["on"] == ["n2"]


def test_it_writes_the_address_into_the_service_once(w):
    w.services = [service()]
    w.todo["services"] = {"u1": {"address": "10.0.0.50", "reason": None}}
    w.a.step()
    path = "/api/v1/namespaces/shop/services/web/status"
    assert w.said == [("PATCH", path, {"status": {"loadBalancer": {"ingress": [{"ip": "10.0.0.50"}]}}})]
    w.services[0]["status"] = {"loadBalancer": {"ingress": [{"ip": "10.0.0.50", "ipMode": "VIP"}]}}
    w.a.step()
    assert len(w.said) == 1
    w.todo["services"]["u1"]["address"] = None   # another one is being made
    w.a.step()
    assert w.said[1:] == [("PATCH", path, {"status": {"loadBalancer": {"ingress": []}}})]


def test_a_service_that_cloudx_does_not_know_is_left_alone(w):
    """Such as in a cluster that has the ServiceLB of K3s."""
    w.services = [service(status={"loadBalancer": {"ingress": [{"ip": "10.0.0.7"}]}})]
    w.todo["services"] = {}
    w.a.step()
    assert w.said == []


def test_a_service_that_goes_in_the_meantime_does_not_stop_the_others(w, monkeypatch):
    w.services, asked = [service(), service("b", "u2")], []
    w.todo["services"] = {u: {"address": "10.0.0.50", "reason": None} for u in ("u1", "u2")}
    monkeypatch.setattr(agent, "kube", lambda method, path, body=None: w.api(method, path) if method == "GET" else asked.append(path) or 1 / 0)
    assert w.a.step() is True and [p.split("/")[-2] for p in asked] == ["web", "b"]


def test_pods_that_cannot_be_looked_at_stop_nothing_else(w):
    w.todo |= {"scale": {"size": None}, "drain": ["n2"]}
    w.a.step()
    w.machines, w.pods = [machine("n1")], [pod("x", cpu="lots", node="n1")]
    assert w.a.step() is True and "scale" not in w.sent[-1] and w.popen


def test_why_there_is_no_load_balancer_is_told_once(w):
    w.services = [service()]
    w.todo["services"] = {"u1": {"address": None, "reason": "Quota exceeded"}}
    w.a.step(), w.a.step()
    ((method, path, event),) = w.said
    assert (method, path) == ("POST", "/api/v1/namespaces/shop/events") and event["involvedObject"] == {"apiVersion": "v1", "kind": "Service", "namespace": "shop", "name": "web", "uid": "u1"}
    assert (event["type"], event["reason"], event["message"]) == ("Warning", "LoadBalancer", "Quota exceeded")
    w.todo["services"]["u1"]["reason"] = "something else"
    w.a.step()
    assert len(w.said) == 2


# --- more or fewer workers ---

GI = 2 ** 30


def machine(name, cpu="2", memory="4Gi", master=False, ready="True", at="2026-12-29T00:00:00Z", labels=None, **spec):
    return {"metadata": {"name": name, "creationTimestamp": at, "labels": {**({"node-role.kubernetes.io/control-plane": "true"} if master else {}), **(labels or {})}},
            "spec": spec, "status": {"nodeInfo": {"kubeletVersion": "v1.30"}, "allocatable": {"cpu": cpu, "memory": memory, "pods": "110"}, "conditions": [{"type": "Ready", "status": ready}]}}


def pod(name, cpu="500m", memory="64Mi", node=None, owner="ReplicaSet", why="0/2 nodes are available: 2 Insufficient cpu.", phase=None, meta=None, **spec):
    return {"metadata": {"uid": name, "name": name, "namespace": "shop", "labels": {"app": name[0]}, **({"ownerReferences": [{"kind": owner}]} if owner else {}), **(meta or {})},
            "spec": {"containers": [{"resources": {"requests": {"cpu": cpu, "memory": memory}}}], **({"nodeName": node} if node else {}), **spec},
            "status": {"phase": phase or ("Running" if node else "Pending"), "conditions": [] if node else [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": why}]}}


class Look:
    def __init__(self):
        self.s, self.now, self.budgets, self.local = agent.Scale(), 0, [], {}

    def __call__(self, nodes, pods, after=0, size=None):
        self.now += after
        return self.s.look(nodes, pods, lambda: self.budgets, self.local, size, self.now)


@pytest.fixture
def look():
    return Look()


@pytest.mark.parametrize("text, number", [("100m", .1), ("2", 2), ("0.5", .5), ("250000n", .00025), ("128Mi", 128 * 2 ** 20), ("1e3", 1000), ("5E", 5e18), ("1G", 1e9), (3, 3), ("12e6", 12e6), ("1Ki", 1024)])
def test_amounts_as_kubernetes_writes_them(text, number):
    assert agent.amount(text) == pytest.approx(number)


def test_what_a_pod_needs():
    r = lambda cpu, memory="0": {"resources": {"requests": {"cpu": cpu, "memory": memory}}}   # noqa: E731
    p = {"spec": {"containers": [r("100m", "1Mi"), {}, r("200m")], "initContainers": [r("250m", "3Mi"), {**r("50m"), "restartPolicy": "Always"}], "overhead": {"cpu": "10m"}}}
    assert agent.needs(p) == pytest.approx((.36, 3 * 2 ** 20, 1))
    p["spec"]["initContainers"].append(r("1"))
    assert agent.needs(p)[0] == pytest.approx(1.01)
    p["spec"]["resources"] = {"requests": {"cpu": "3"}}
    assert agent.needs(p)[0] == pytest.approx(3.01)


def test_pods_without_room_for_30_seconds_need_a_worker(look):
    nodes, pods = [machine("m", master=True), machine("a")], [pod("x1", "1900m", node="m"), pod("x2", "1900m", node="a"), pod("p1")]
    assert look(nodes, pods)["grow"] == 0
    assert look(nodes, pods, 29)["grow"] == 0
    assert look(nodes, pods, 1)["grow"] == 1
    assert look(nodes, pods[:2], 10)["grow"] == 0
    assert look(nodes, pods, 10)["grow"] == 0   # it waits again from the start


def test_as_many_workers_as_the_pods_need(look):
    nodes = [machine("a")]
    full, wait = [pod("x", "1500m", node="a"), pod("d", "400m", node="a", owner="DaemonSet")], [pod(f"p{i}", "750m") for i in range(5)]
    look(nodes, full + wait)
    got = look(nodes, full + wait, 30)
    assert got["grow"] == 3 and got["size"] == pytest.approx([1.6, 4 * GI - 64 * 2 ** 20, 109])   # what a daemon set takes on every worker is gone
    room = nodes + [machine("b", at="2026-12-29T01:00:00Z")]
    assert look(room, full + wait, 5)["grow"] == 2   # one that has just come takes two of them


@pytest.mark.parametrize("more", [
    {"why": "0/1 nodes are available: 1 node(s) didn't match Pod's node affinity/selector."}, {"owner": "DaemonSet"}, {"cpu": "2100m"},
    {"meta": {"deletionTimestamp": "x"}}, {"cpu": "1", "memory": "5Gi"}])
def test_pods_that_another_worker_would_not_help(look, more):
    nodes, pods = [machine("a")], [pod("x", "1900m", node="a"), pod("p", **more)]
    look(nodes, pods)
    assert look(nodes, pods, 60)["grow"] == 0


def test_a_pod_that_does_not_go_where_there_is_room_asks_no_more(look):
    """Its volume is on another node, for example: every new worker would be in vain."""
    full, empty = [machine("a")], [machine("a"), machine("b")]
    pods = [pod("x", "1900m", node="a"), pod("p")]
    look(full, pods)
    assert look(full, pods, 30)["grow"] == 1
    assert look(empty, pods, 60)["grow"] == 0 and look(empty, pods, 61)["grow"] == 0
    assert look(full, pods, 700)["grow"] == 0


def test_the_first_worker(look):
    """How much room it has is not known, or CloudX remembers it."""
    nodes, pods = [machine("m", master=True)], [pod("x", "2", node="m"), pod("p", "3"), pod("q", "3")]
    look(nodes, pods)
    assert look(nodes, pods, 30) == {"grow": 1, "spare": None, "size": None}
    assert look(nodes, pods, size=[4, 4 * GI, 100])["grow"] == 2
    assert look(nodes, pods, size=[2, 4 * GI, 100])["grow"] == 0


@pytest.mark.parametrize("node", [{"ready": "False"}, {"unschedulable": True}, {"taints": [{"key": "k", "effect": "NoSchedule"}]}])
def test_nodes_that_take_no_pods_have_no_room(look, node):
    nodes, pods = [machine("a"), machine("b", **node)], [pod("x", "1900m", node="a"), pod("p")]
    look(nodes, pods)
    assert look(nodes, pods, 30)["grow"] == 1


def idle(look, nodes, pods, seconds=600):
    look(nodes, pods)
    assert look(nodes, pods, seconds - 1)["spare"] is None
    return look(nodes, pods, 1)["spare"]


def test_a_worker_that_is_hardly_used_for_ten_minutes_can_go(look):
    nodes = [machine("m", master=True), machine("a"), machine("b")]
    pods = [pod("x", "1200m", node="a"), pod("y", "300m", node="b"), pod("d", "100m", node="b", owner="DaemonSet"), pod("z", "1", node="b", phase="Succeeded", owner=None)]
    assert idle(look, nodes, pods) == "b"


def test_the_ten_minutes_begin_again_when_it_is_used(look):
    nodes, some = [machine("a"), machine("b")], [pod("x", "1200m", node="a"), pod("y", "300m", node="b")]
    look(nodes, some), look(nodes, some + [pod("z", node="b", memory="3Gi")], 300)
    assert idle(look, nodes, some) == "b"


def test_the_least_used_goes_first_and_a_master_never(look):
    nodes = [machine("m", master=True), machine("a"), machine("b"), machine("c")]
    assert idle(look, nodes, [pod("x", "300m", node="a"), pod("y", "200m", node="b"), pod("z", "400m", node="c")]) == "b"


SELECTS = {"metadata": {"namespace": "shop"}, "spec": {"selector": {"matchLabels": {"app": "y"}}}, "status": {"disruptionsAllowed": 0}}


@pytest.mark.parametrize("what", [
    {"owner": None}, {"meta": {"annotations": {"cluster-autoscaler.kubernetes.io/safe-to-evict": "false"}}}, {"nodeSelector": {"disk": "ssd"}}, {"cpu": "850m"},
    {"affinity": {"nodeAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": {}}}}, {"affinity": {"podAntiAffinity": {"requiredDuringSchedulingIgnoredDuringExecution": [{}]}}}])
def test_a_worker_stays_when_a_pod_of_it_cannot_move(look, what):
    nodes = [machine("a"), machine("b", labels={"disk": "ssd"})]
    assert idle(look, nodes, [pod("x", "1200m", node="a"), pod("y", **{"cpu": "300m", "node": "b", **what})]) is None


@pytest.mark.parametrize("change, spare", [
    ({}, None), ({"status": {"disruptionsAllowed": 1}}, "b"), ({"metadata": {"namespace": "x"}}, "b"), ({"spec": {"selector": {"matchLabels": {"app": "z"}}}}, "b"),
    ({"spec": {"selector": {"matchExpressions": [{"key": "app", "operator": "In", "values": ["y"]}, {"key": "no", "operator": "DoesNotExist"}]}}}, None),
    ({"spec": {"selector": {"matchExpressions": [{"key": "app", "operator": "NotIn", "values": ["y"]}]}}}, "b"), ({"spec": {"selector": {}}}, None), ({"spec": {}}, "b")])
def test_a_disruption_budget_that_is_used_up_keeps_a_worker(look, change, spare):
    look.budgets = [{**SELECTS, **change}]
    assert idle(look, [machine("a"), machine("b")], [pod("x", "1200m", node="a"), pod("y", "300m", node="b")]) == spare


def test_a_worker_with_volumes_on_its_disk_stays(look):
    look.local = {"b": 1}
    assert idle(look, [machine("a"), machine("b")], [pod("x", "1200m", node="a")]) is None


def test_no_worker_goes_while_pods_wait(look):
    nodes, pods = [machine("a"), machine("b")], [pod("x", "1200m", node="a"), pod("p", "1900m")]
    look(nodes, pods)
    assert look(nodes, pods, 700)["spare"] is None


def test_it_looks_at_pods_only_when_asked(w):
    w.a.step()
    w.todo["scale"] = {"size": [2, GI, 100]}
    w.machines, w.pods = [machine("n1")], [pod("p", "3")]
    w.a.step()
    assert "scale" not in w.sent[0] and "scale" not in w.sent[1]
    w.a.step()
    assert w.sent[2]["scale"] == {"grow": 0, "spare": None, "size": [2, 4 * GI, 110]}
    del w.todo["scale"]
    w.a.step(), w.a.step()
    assert "scale" not in w.sent[-1]


def test_it_asks_the_api_server_of_its_own_node(monkeypatch, tmp_path):
    import io
    (tmp_path / "auth").write_text("tok-1,admin,admin,system:masters\n")
    monkeypatch.setattr(agent, "USERS", str(tmp_path / "auth"))
    monkeypatch.setattr(agent.ssl, "create_default_context", lambda cafile: SimpleNamespace(cafile=cafile, verify_flags=agent.ssl.VERIFY_X509_STRICT))
    asked = []
    monkeypatch.setattr(agent.urllib.request, "urlopen", lambda req, timeout, context: asked.append((req, context)) or io.BytesIO(b'{"items": []}'))
    assert agent.kube("GET", "/api/v1/nodes") == {"items": []}
    agent.kube("PATCH", "/x", {"a": 1})
    (get, ctx), (patch, _) = asked
    assert (get.full_url, get.get_method(), get.data, get.headers["Authorization"]) == ("https://127.0.0.1:6443/api/v1/nodes", "GET", None, "Bearer tok-1")
    assert (patch.get_method(), patch.data, patch.headers["Content-type"]) == ("PATCH", b'{"a": 1}', "application/merge-patch+json")
    assert ctx.cafile == "/var/lib/rancher/k3s/server/tls/server-ca.crt"


def test_it_needs_nothing_but_python():
    import ast
    tree = ast.parse(Path(agent.__file__).read_text())
    import sys
    names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert names <= set(sys.stdlib_module_names)
