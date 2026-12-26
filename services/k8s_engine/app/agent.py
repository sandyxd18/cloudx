"""Runs as root on the master of a CloudX Kubernetes cluster. k8s-engine-api hands it out, and a new version by itself.

CloudX has no way into the network of a project, so this program asks every few seconds what there is to do, and says how the nodes
are. It has the standard library only, and is not imported by the service."""
import hashlib
import json
import subprocess
import sys
import time
import urllib.request

CONF = "/etc/cloudx-k8s-agent.json"
KUBECTL = ["/usr/local/bin/k3s", "kubectl"]
DRAIN = ["--ignore-daemonsets", "--delete-emptydir-data", "--force", "--timeout=290s"]
EVERY = 10


def kubectl(*args):
    return subprocess.run([*KUBECTL, *args], check=True, capture_output=True, text=True, timeout=60).stdout


def nodes():
    out = []
    for n in json.loads(kubectl("get", "nodes", "-o", "json"))["items"]:
        ready = next((c["status"] for c in n["status"].get("conditions", []) if c["type"] == "Ready"), "Unknown")
        out.append({"name": n["metadata"]["name"], "ready": ready == "True", "version": n["status"]["nodeInfo"]["kubeletVersion"]})
    return out


class Agent:
    def __init__(self, conf, version):
        self.conf, self.version = conf, version
        self.drains = {}    # name -> the running kubectl
        self.drained = set()

    def ask(self, body):
        req = urllib.request.Request(self.conf["url"] + "/agent/sync", json.dumps(body).encode(), {
            "Content-Type": "application/json", "X-Cluster-Agent": self.conf["token"]})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    def step(self):
        """False when there is a newer version of this program."""
        for name, p in list(self.drains.items()):
            if p.poll() is not None:
                del self.drains[name]
                if p.returncode == 0:
                    self.drained.add(name)   # otherwise it is tried again for as long as it is asked for
        todo = self.ask({"nodes": nodes(), "drained": sorted(self.drained)})
        if todo["version"] != self.version:
            return bool(self.drains)   # not in the middle of a drain
        self.drained &= set(todo["drain"])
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
