"""One container does not hold up the others of its node, and one that ends is not started without end."""
import threading
from types import SimpleNamespace

import pytest

from services.container_worker.app import main as w

C = {"id": "aaaaaaaa-1", "image": "nginx:1.27", "command": [], "env": {}, "cpu": 0.5, "memory_mb": 128, "port_name": "port-1", "mac": "fa:16:3e:00:00:02",
     "ip": "10.0.0.5", "prefix": 24, "gateway": "10.0.0.1", "dns": [], "data_path": None, "want": "running", "status": "creating", "restart_policy": "always"}


def finish(cid=None):
    """Wait for what runs: that of one container, or all."""
    for f in [w._busy[cid]] if cid else [*w._busy.values(), *w._pulls.values()]:
        f.exception(5)


class Node:
    """Docker, and container-api with what this node has to run."""

    def __init__(self):
        self.want, self.have, self.images, self.cmds, self.reports = {}, {}, {"docker.io/library/nginx:1.27"}, [], []
        self.exits, self.hold, self.time, self.refuse, self.nope, self.limits = {}, {}, 1000.0, False, None, {}
        self.envs, self.private = [], set()

    def after_ps(self):
        pass

    def add(self, cid, **k):
        self.want[cid] = {**C, "id": cid, **k}

    def sh(self, *cmd, ok=False, timeout=120, env=None):
        self.cmds.append(" ".join(cmd))
        self.envs.append(env)
        if self.nope and " ".join(cmd).startswith(self.nope):
            raise RuntimeError(f"{self.nope} failed")
        if cmd[0] != "docker":
            return ""
        name = next((a[3:] for a in cmd if a.startswith("ct-")), None)
        if cmd[1] == "pull":
            if gate := self.hold.get(cmd[-1]):
                assert gate.wait(5)
            if "/no" in cmd[-1]:
                raise RuntimeError("docker pull failed: not found")
            if cmd[-1] in self.private and not (env and "DOCKER_CONFIG" in env):
                raise RuntimeError("docker pull failed: denied")
            self.images.add(cmd[-1])
        elif cmd[1:3] == ("image", "rm"):
            self.images.remove(cmd[-1])
        elif cmd[1:3] == ("image", "inspect"):
            if cmd[-1] not in self.images:
                raise RuntimeError("no such image")
        elif cmd[1] == "create":
            self.have[name] = ["created", 0]
            self.limits[name] = (cmd[cmd.index("--cpus") + 1], cmd[cmd.index("--memory") + 1])
        elif cmd[1] == "update":
            self.limits[name] = (cmd[3], cmd[5])
        elif cmd[1] in ("start", "restart"):
            if gate := self.hold.get(f"start {name}"):
                assert gate.wait(5)
            if "bad" in name:
                raise RuntimeError("docker start failed: no such file")
            self.have[name] = ["exited", self.exits[name]] if name in self.exits else ["running", 0]
        elif cmd[1] == "stop":
            if gate := self.hold.get(name):
                assert gate.wait(5)
            self.have[name] = ["exited", 137]
        elif cmd[1] == "rm":
            self.have.pop(name, None)
        elif cmd[1] == "ps":
            out = "".join(f"ct-{c} {s}\n" for c, (s, _) in self.have.items())
            self.after_ps()
            return out
        elif cmd[1] == "inspect":
            if "NanoCpus" in cmd[3]:
                return "".join(f"/{a} {int(float(self.limits[a[3:]][0]) * 1e9)} {int(self.limits[a[3:]][1][:-1]) * 2 ** 20}\n" for a in cmd[4:] if a[3:] in self.limits)
            return f"{self.have[name][1]}\n" if "ExitCode" in cmd[3] else "77\n"
        return ""

    def post(self, url, json, **k):
        if self.refuse:
            raise w.requests.ConnectionError("away")
        self.reports.append(json["containers"])
        for cid, r in json["containers"].items():
            if r["state"] == "deleted":
                del self.want[cid]
                continue
            self.want[cid]["status"] = r["state"]
            if r.get("restarted") and self.want[cid]["want"] == "restart":
                self.want[cid]["want"] = "running"
        return SimpleNamespace(raise_for_status=lambda: None)

    def tick(self, n=1, settle=True):
        for _ in range(n):
            w.tick()
            if settle:
                finish()

    def did(self, what):
        return [c for c in self.cmds if c.startswith(what)]


@pytest.fixture
def node(monkeypatch, tmp_path):
    n = Node()
    for name in ("_pids", "_failed", "_busy", "_pulls", "_exits", "_limits"):
        monkeypatch.setattr(w, name, {})
    for name in ("_gone", "_restarted", "_heard"):
        monkeypatch.setattr(w, name, set())
    monkeypatch.setattr(w, "sh", n.sh)
    monkeypatch.setattr(w, "logs_of", lambda cid: "log")
    monkeypatch.setattr(w, "STATE", tmp_path)
    w.images.note(tmp_path, "docker.io/library/nginx:1.27", private=False, there=False)
    monkeypatch.setattr(w.images, "check_address", lambda image: None)
    monkeypatch.setattr(w, "clock", lambda: n.time)
    monkeypatch.setattr(w.catalog, "url", lambda *a, **k: "http://api")
    monkeypatch.setattr(w.requests, "get", lambda url, **k: SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"containers": [dict(c) for c in n.want.values()]}))
    monkeypatch.setattr(w.requests, "post", n.post)
    return n


def test_a_long_pull_holds_up_nobody(node):
    gate = node.hold["docker.io/library/big:1"] = threading.Event()
    node.add("big", image="big:1")
    node.add("web")
    node.tick(settle=False)
    finish("web")
    node.tick(settle=False)
    assert node.reports[-1]["web"]["state"] == "running" and "big" not in node.reports[-1] and len(node.did("docker pull")) == 1
    node.want["big"]["want"] = "deleting"
    node.tick(settle=False)
    finish("big")
    node.tick(settle=False)
    assert "big" not in node.want       # deleted while its image is still on the way
    gate.set()
    node.tick(2)
    assert not [c for c in node.did("docker create") if "ct-big" in c]


def test_a_slow_stop_holds_up_nobody(node):
    node.add("old")
    node.tick(2)
    gate = node.hold["old"] = threading.Event()
    node.want["old"]["want"] = "stopped"
    node.add("web")
    node.tick(settle=False)
    finish("web")
    node.tick(settle=False)
    assert node.reports[-1]["web"]["state"] == "running" 
    gate.set()
    finish()
    assert len(node.did("docker stop")) == 1


def test_what_ends_while_the_node_is_looked_at_is_told_the_next_time(node):
    gate, asked = threading.Event(), []
    node.hold["start web"] = gate

    def after_ps():
        asked.append(1)
        if len(asked) == 2:   # the list for the report is there, with `web` as it was before its start
            gate.set()
            finish("web")
    node.after_ps = after_ps
    node.add("web", want="restart")
    node.have["web"] = ["exited", 3]
    node.tick()
    assert node.reports == []
    node.tick()
    assert node.reports[-1]["web"]["state"] == "running"


def test_an_image_that_does_not_exist(node):
    node.add("a", image="nope:1")
    node.add("b", image="nope:1")
    node.tick(4)
    assert {r["state"] for r in node.reports[-1].values()} == {"error"} and "not found" in node.reports[-1]["a"]["error"]
    assert len(node.did("docker pull")) == 1 and node.did("docker create") == []


def test_start_tries_again_what_failed(node):
    node.add("bad")
    node.tick(4)
    assert node.want["bad"]["status"] == "error" and len(node.did("docker start")) == 1
    node.want["bad"]["status"] = "creating"      # what `start` does in the API
    node.tick(3)
    assert len(node.did("docker start")) == 2 and node.want["bad"]["status"] == "error"


def test_a_failure_is_told_even_when_the_first_report_got_lost(node):
    node.add("bad")
    node.tick()
    node.refuse = True
    with pytest.raises(w.requests.ConnectionError):
        node.tick()
    node.refuse = False
    node.tick(2)
    assert node.want["bad"]["status"] == "error" and len(node.did("docker start")) == 1


def test_a_container_that_ends_is_started_later_and_later(node):
    node.exits = {"job": 3}
    node.add("job")
    starts = []
    for _ in range(200):
        node.tick()
        node.time += 5
        starts.append(len(node.did("docker start")))
    assert 5 <= starts[-1] <= 9      # in 1000 s; it was one every 5 s
    last = node.reports[-1]["job"]
    assert last["state"] == "error" and "code 3" in last["error"]


def test_one_that_ran_long_enough_is_started_at_once(node):
    node.add("web")
    node.tick(2)
    for _ in range(3):
        node.time += 700
        node.tick()
        node.have["web"] = ["exited", 1]
        node.tick(2)
        assert node.have["web"][0] == "running"


def test_one_that_ends_well_is_stopped_and_not_in_error(node):
    node.exits = {"job": 0}
    node.add("job")
    node.tick(3)
    assert node.reports[-1]["job"]["state"] == "stopped" and "code 0" in node.reports[-1]["job"]["error"]


def test_a_restart_is_done_once(node):
    node.add("web")
    node.tick(2)
    node.exits = {"web": 1}
    node.want["web"]["want"] = "restart"
    node.tick()
    node.refuse = True
    with pytest.raises(w.requests.ConnectionError):
        node.tick()
    node.refuse = False
    node.tick(3)
    assert len(node.did("docker restart")) == 1 and node.want["web"]["want"] == "running"
    node.exits = {}
    node.want["web"]["want"] = "restart"
    node.tick(3)
    assert len(node.did("docker restart")) == 2 and node.reports[-1]["web"]["state"] == "running"


def test_a_deletion_is_told_until_it_is_heard(node):
    node.add("web")
    node.tick(2)
    node.want["web"]["want"] = "deleting"
    node.tick()
    node.refuse = True
    with pytest.raises(w.requests.ConnectionError):
        node.tick()
    node.refuse = False
    node.tick()
    assert node.want == {} and len(node.did("docker rm")) == 1
    node.tick()
    assert (w._gone, w._pids, w._failed, w._exits) == (set(), {}, {}, {})


def test_logs_do_not_fill_the_disk(node):
    node.add("web")
    node.tick()
    assert "--log-driver json-file --log-opt max-size=10m --log-opt max-file=2" in node.did("docker create")[0]
