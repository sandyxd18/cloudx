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
        self.kube, self.popen, self.sent, self.todo = [], [], [], {"version": "v1", "drain": [], "forget": []}
        self.rc = None
        self.a = agent.Agent({"url": "http://x", "token": "t"}, "v1")
        self.a.ask = lambda body: self.sent.append(body) or self.todo
        mp.setattr(agent, "kubectl", self.kubectl)
        mp.setattr(agent.subprocess, "Popen", lambda cmd: self.popen.append(cmd) or SimpleNamespace(poll=lambda: self.rc, returncode=self.rc) if self.rc is None else self.done(cmd))

    def done(self, cmd):
        self.popen.append(cmd)
        return SimpleNamespace(poll=lambda: self.rc, returncode=self.rc)

    def kubectl(self, *args):
        self.kube.append(args)
        return json.dumps({"items": [{"metadata": {"name": "n1"}, "status": {"nodeInfo": {"kubeletVersion": "v1.30"}, "conditions": [
            {"type": "MemoryPressure", "status": "False"}, {"type": "Ready", "status": "True"}]}},
            {"metadata": {"name": "n2"}, "status": {"nodeInfo": {"kubeletVersion": "v1.30"}, "conditions": [{"type": "Ready", "status": "Unknown"}]}}]})


@pytest.fixture
def w(monkeypatch):
    return World(monkeypatch)


def test_it_says_how_the_nodes_are(w):
    assert w.a.step() is True
    assert w.sent == [{"nodes": [{"name": "n1", "ready": True, "version": "v1.30"}, {"name": "n2", "ready": False, "version": "v1.30"}], "drained": []}]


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
