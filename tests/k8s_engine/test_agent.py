"""The program that runs on the master."""
import importlib.util
import json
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
        mp.setattr(agent, "kubectl", self.kubectl)
        mp.setattr(agent.subprocess, "Popen", lambda cmd: self.popen.append(cmd) or SimpleNamespace(poll=lambda: self.rc, returncode=self.rc) if self.rc is None else self.done(cmd))

    def done(self, cmd):
        self.popen.append(cmd)
        return SimpleNamespace(poll=lambda: self.rc, returncode=self.rc)

    def kubectl(self, *args):
        self.kube.append(args)
        if args[1] == "pv":
            return json.dumps({"items": self.pvs})
        return json.dumps({"items": [{"metadata": {"name": "n1", "annotations": self.left}, "status": {"nodeInfo": {"kubeletVersion": "v1.30"}, "conditions": [
            {"type": "MemoryPressure", "status": "False"}, {"type": "Ready", "status": "True"}, {"type": "EtcdIsVoter", "status": self.voter}]}},
            {"metadata": {"name": "n2"}, "status": {"nodeInfo": {"kubeletVersion": "v1.30"}, "conditions": [{"type": "Ready", "status": "Unknown"}]}}]})


@pytest.fixture
def w(monkeypatch):
    return World(monkeypatch)


def test_it_says_how_the_nodes_are(w):
    assert w.a.step() is True
    assert w.sent == [{"node": "n1", "nodes": [{"name": "n1", "ready": True, "version": "v1.30", "volumes": 0}, {"name": "n2", "ready": False, "version": "v1.30", "volumes": 0}], "emptied": [], "drained": []}]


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
    monkeypatch.setattr(agent, "kubectl", lambda *a: 1 / 0)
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
    assert cmd[2:4] == ["drain", "n2"] and "--ignore-daemonsets" in cmd and "--force" in cmd
    w.a.step()
    assert len(w.popen) == 1 and w.sent[-1]["drained"] == ["n2"]
    w.todo["drain"] = []
    w.a.step(), w.a.step()
    assert w.sent[-1]["drained"] == []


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


def test_it_needs_nothing_but_python():
    import ast
    tree = ast.parse(Path(agent.__file__).read_text())
    import sys
    names = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert names <= set(sys.stdlib_module_names)
