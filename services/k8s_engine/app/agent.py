"""Runs as root on the master of a CloudX Kubernetes cluster. k8s-engine-api hands it out, and a new version by itself.

CloudX has no way into the network of a project, so this program asks every few seconds what there is to do, and says how the nodes
are. It has the standard library only, and is not imported by the service."""
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

CONF = "/etc/cloudx-k8s-agent.json"
KUBECTL = ["/usr/local/bin/k3s", "kubectl"]
DRAIN = ["--ignore-daemonsets", "--delete-emptydir-data", "--force", "--timeout=290s"]
EVERY = 10
LEAVE, LEFT = "etcd.k3s.cattle.io/remove", "etcd.k3s.cattle.io/removed-node-name"   # K3s takes a master out of etcd when asked by the first


def kubectl(*args):
    return subprocess.run([*KUBECTL, *args], check=True, capture_output=True, text=True, timeout=60).stdout


# K3s joins again by itself when it starts on a server that was taken out of etcd. Its server is deleted soon after: a member that is dead.
STAY_DOWN = "/run/systemd/system/k3s.service.d/leaving.conf"
FIRST = 30   # seconds for the agent of that master to hear of it


def stay_down():
    if not os.path.exists(STAY_DOWN):
        os.makedirs(os.path.dirname(STAY_DOWN), exist_ok=True)
        with open(STAY_DOWN, "w") as f:
            f.write("[Service]\nRestart=no\n")
        subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=60)


def items(kind):
    return json.loads(kubectl("get", kind, "-o", "json"))["items"]


def volumes():
    """How many volumes each node has on its own disk: they are bound to it."""
    count = {}
    for v in items("pv"):
        for term in v["spec"].get("nodeAffinity", {}).get("required", {}).get("nodeSelectorTerms", []):
            for e in term.get("matchExpressions", []):
                if e["key"] == "kubernetes.io/hostname" and e["operator"] == "In":
                    for name in e["values"]:
                        count[name] = count.get(name, 0) + 1
    return count


def nodes():
    """(how they are, the names of those that left etcd). A master is ready when it also has a vote there."""
    out, left, local = [], set(), volumes()
    for n in items("nodes"):
        name, is_ = n["metadata"]["name"], {c["type"]: c["status"] for c in n["status"].get("conditions", [])}
        out.append({"name": name, "ready": is_.get("Ready") == "True" and is_.get("EtcdIsVoter") != "False",
                    "version": n["status"]["nodeInfo"]["kubeletVersion"], "volumes": local.get(name, 0)})
        if LEFT in n["metadata"].get("annotations", {}):
            left.add(name)
    return out, left


class Agent:
    def __init__(self, conf, version):
        self.conf, self.version = conf, version
        self.drains = {}    # name -> the running kubectl
        self.drained = set()
        self.masters = set()   # of those to drain
        self.leave = {}     # masters that are drained -> when that was heard first

    def ask(self, body):
        req = urllib.request.Request(self.conf["url"] + "/agent/sync", json.dumps(body).encode(), {
            "Content-Type": "application/json", "X-Cluster-Agent": self.conf["token"]})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    def step(self):
        """False when there is a newer version of this program."""
        me = socket.gethostname().lower()
        try:
            seen, left = nodes()
        except Exception:
            if self.ask({"node": me, "nodes": None}).get("leaving"):   # a master that goes hears it although K3s is down there
                stay_down()
            raise
        for name, p in list(self.drains.items()):
            if p.poll() is not None:
                del self.drains[name]
                if p.returncode == 0 or name in self.masters:
                    self.drained.add(name)   # a worker is tried again for as long as it is asked for, a master had its time
        todo = self.ask({"node": me, "nodes": seen, "emptied": sorted(self.drained & self.masters),
                         "drained": sorted(self.drained - self.masters | self.leave.keys() & left)})
        if todo["version"] != self.version:
            return bool(self.drains)   # not in the middle of a drain
        if todo.get("leaving"):
            stay_down()
        self.drained &= set(todo["drain"])
        self.masters = set(todo["masters"])
        self.leave = {name: self.leave.get(name, time.monotonic()) for name in todo["leave"]}
        for name, since in self.leave.items():
            if name not in left and time.monotonic() - since >= FIRST:
                print("take out of etcd", name, flush=True)
                kubectl("annotate", "node", name, f"{LEAVE}=true", "--overwrite")
        for name in todo["drain"]:
            if name not in self.drains and name not in self.drained:
                print("drain", name, flush=True)
                self.drains[name] = subprocess.Popen([*KUBECTL, "drain", name, *DRAIN])
        for name in todo["forget"]:
            print("forget", name, flush=True)
            kubectl("delete", "node", name, "--ignore-not-found", "--wait=false")
        return True


def main():
    with open(__file__, "rb") as f:
        version = hashlib.sha256(f.read()).hexdigest()
    with open(CONF) as f:
        agent = Agent(json.load(f), version)
    while True:
        try:
            if not agent.step():
                sys.exit("a newer version is there")
        except Exception as exc:   # the cluster or CloudX is away for a moment
            print(type(exc).__name__, exc, flush=True)
        time.sleep(EVERY)


if __name__ == "__main__":
    main()
