"""Runs as root on the master of a CloudX Kubernetes cluster. k8s-engine-api hands it out, and a new version by itself.

CloudX has no way into the network of a project, so this program asks every few seconds what there is to do, and says how the nodes
are. It has the standard library only, and is not imported by the service."""
import hashlib
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

CONF = "/etc/cloudx-k8s-agent.json"
KUBECTL = ["/usr/local/bin/k3s", "kubectl"]
API, API_CA, USERS = "https://127.0.0.1:6443", "/var/lib/rancher/k3s/server/tls/server-ca.crt", "/etc/rancher/k3s/token-auth"
# A pod has its own time to stop, and 30 seconds more. A node that is dead never says that one has stopped, and its volumes wait for that.
DRAIN = ["--ignore-daemonsets", "--delete-emptydir-data", "--force", "--timeout=290s", "--skip-wait-for-delete-timeout=30"]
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


def kube(method, path, body=None):
    """The API server on this master. Not with kubectl: to start it every few seconds takes a tenth of a processor."""
    with open(USERS) as f:
        token = f.read().split(",")[0]
    trust = ssl.create_default_context(cafile=API_CA)
    trust.verify_flags &= ~ssl.VERIFY_X509_STRICT   # Python 3.13 wants more of a CA than K3s writes
    req = urllib.request.Request(API + path, None if body is None else json.dumps(body).encode(), {
        "Authorization": f"Bearer {token}", "Content-Type": "application/merge-patch+json" if method == "PATCH" else "application/json"}, method=method)
    with urllib.request.urlopen(req, timeout=30, context=trust) as r:
        return json.load(r)


def items(path):
    return kube("GET", path)["items"] or []


def volumes():
    """How many volumes each node has on its own disk: they are bound to it."""
    count = {}
    for v in items("/api/v1/persistentvolumes"):
        for term in v["spec"].get("nodeAffinity", {}).get("required", {}).get("nodeSelectorTerms", []):
            for e in term.get("matchExpressions", []):
                if e["key"] == "kubernetes.io/hostname" and e["operator"] == "In":
                    for name in e["values"]:
                        count[name] = count.get(name, 0) + 1
    return count


def nodes(all_nodes, local):
    """(how they are, the names of those that left etcd). A master is ready when it also has a vote there."""
    out, left = [], set()
    for n in all_nodes:
        name, is_ = n["metadata"]["name"], {c["type"]: c["status"] for c in n["status"].get("conditions", [])}
        out.append({"name": name, "ready": is_.get("Ready") == "True" and is_.get("EtcdIsVoter") != "False",
                    "version": n["status"]["nodeInfo"]["kubeletVersion"], "volumes": local.get(name, 0)})
        if LEFT in n["metadata"].get("annotations", {}):
            left.add(name)
    return out, left


# --- services of the type LoadBalancer ---

FLOATING = "cloudx.io/floating-network"   # annotation: the external network that gives the load balancer a public address


def path_of(meta, kind="services"):
    return f"/api/v1/namespaces/{meta['namespace']}/{kind}"


def with_pods(meta):
    """The nodes that have a pod of the service that is ready."""
    query = urllib.parse.urlencode({"labelSelector": f"kubernetes.io/service-name={meta['name']}"})
    slices = items(f"/apis/discovery.k8s.io/v1/namespaces/{meta['namespace']}/endpointslices?{query}")
    return sorted({e["nodeName"] for s in slices for e in s.get("endpoints") or [] if e.get("nodeName") and e.get("conditions", {}).get("ready") is not False})


def wanted(services):
    """What CloudX has to know of them."""
    return [{"uid": s["metadata"]["uid"], "namespace": s["metadata"]["namespace"], "name": s["metadata"]["name"],
             "ports": [[p.get("protocol", "TCP"), p["port"], p.get("nodePort") or 0] for p in s["spec"]["ports"]],
             "sources": s["spec"].get("loadBalancerSourceRanges") or [], "sticky": s["spec"].get("sessionAffinity") == "ClientIP",
             "floating_network": (s["metadata"].get("annotations", {}).get(FLOATING) or "")[:255] or None,
             "on": with_pods(s["metadata"]) if s["spec"].get("externalTrafficPolicy") == "Local" else None} for s in services]


# --- more or fewer workers ---

UNITS = {"n": 1e-9, "u": 1e-6, "m": 1e-3, "": 1, **{u: 1000 ** i for i, u in enumerate("kMGTPE", 1)}, **{u + "i": 1024 ** i for i, u in enumerate("KMGTPE", 1)}}
WAITS, IDLE = 30, 600   # seconds until a pod without room asks for a worker, and until one that is hardly used may go
IN_VAIN = 60            # so long after there is room for a pod that still waits, something else is in its way
NO_ROOM = re.compile(r"Insufficient (cpu|memory)|Too many pods")
STAY = "cluster-autoscaler.kubernetes.io/safe-to-evict"


def amount(text):
    number, unit = re.fullmatch(r"([0-9.]+(?:[eE][+-]?\d+)?)(|[numkMGTPE]|[KMGTPE]i)", str(text)).groups()
    return float(number) * UNITS[unit]


def needs(pod):
    """(processors, bytes of memory, 1 pod), as the scheduler counts them."""
    spec, out = pod["spec"], []
    for what in ("cpu", "memory"):
        of = lambda c: amount(c.get("resources", {}).get("requests", {}).get(what, 0))   # noqa: B023, E731
        first = spec.get("initContainers", [])
        runs = sum(map(of, spec["containers"])) + sum(of(c) for c in first if c.get("restartPolicy") == "Always")
        out.append((of(spec) or max([runs, *map(of, first)])) + amount(spec.get("overhead", {}).get(what, 0)))
    return (*out, 1)


def fits(need, room):
    return all(n <= r + 1e-9 for n, r in zip(need, room))


def take(need, room):
    room[:] = [r - n for r, n in zip(room, need)]


def owned_by(pod):
    return [o["kind"] for o in pod["metadata"].get("ownerReferences", [])]


def on_its_node(pod):
    """It belongs to its node, and every node has one."""
    return "DaemonSet" in owned_by(pod) or "Node" in owned_by(pod)


def picky(pod):
    """It says where it may be, in a way that is not looked at here."""
    rules = pod["spec"].get("affinity") or {}
    return any("requiredDuringSchedulingIgnoredDuringExecution" in (rules.get(k) or {}) for k in ("nodeAffinity", "podAffinity", "podAntiAffinity"))


def selects(selector, labels):
    if selector is None:
        return False
    if any(labels.get(k) != v for k, v in (selector.get("matchLabels") or {}).items()):
        return False
    is_ = {"In": lambda v, given: v in given, "NotIn": lambda v, given: v not in given, "Exists": lambda v, given: v is not None, "DoesNotExist": lambda v, given: v is None}
    return all(is_[e["operator"]](labels.get(e["key"]), e.get("values") or []) for e in selector.get("matchExpressions") or [])


class Scale:
    """How many workers more the waiting pods need, and which one is not needed."""

    def __init__(self):
        self.waits, self.idle = {}, {}   # when a pod, or a node, was seen like that first
        self.room, self.vain = {}, set()   # pods for which there is room, and those that wait for something else

    def look(self, all_nodes, pods, budgets, local, size, now):
        """`budgets()`: the PodDisruptionBudgets. `local`: volumes on the disk of a node. `size`: the room of a new worker, when there is
        none to look at. The room on masters counts too: K3s runs pods there."""
        here = {n["metadata"]["name"]: n for n in all_nodes if self.takes_pods(n)}
        total = {name: [amount(n["status"]["allocatable"].get(w, 0)) for w in ("cpu", "memory", "pods")] for name, n in here.items()}
        free, on = {name: list(t) for name, t in total.items()}, {name: [] for name in here}
        for p in pods:
            name = p["spec"].get("nodeName")
            if name in here and p["status"].get("phase") not in ("Succeeded", "Failed"):
                on[name].append(p)
                take(needs(p), free[name])
        workers = sorted((name for name, n in here.items() if "node-role.kubernetes.io/control-plane" not in n["metadata"].get("labels", {})),
                         key=lambda name: here[name]["metadata"].get("creationTimestamp") or "")
        if workers:
            size = list(total[workers[-1]])
            for p in on[workers[-1]]:
                if on_its_node(p):
                    take(needs(p), size)
        waiting = [p for p in pods if self.no_room(p)]
        grow = self.more(waiting, free, size, now)
        self.idle = {name: self.idle.get(name, now) for name in workers if max(1 - f / t for f, t in list(zip(free[name], total[name]))[:2] if t) < .5}
        spare = None if waiting else self.less(here, on, free, total, budgets, local, now)
        return {"grow": grow, "spare": spare, "size": size}

    @staticmethod
    def takes_pods(n):
        ready = any(c["type"] == "Ready" and c["status"] == "True" for c in n["status"].get("conditions", []))
        return ready and not n["spec"].get("unschedulable") and not any(t["effect"] in ("NoSchedule", "NoExecute") for t in n["spec"].get("taints") or [])

    @staticmethod
    def no_room(p):
        if p["spec"].get("nodeName") or p["status"].get("nominatedNodeName") or p["metadata"].get("deletionTimestamp") or on_its_node(p):
            return False
        return any(c["type"] == "PodScheduled" and c.get("reason") == "Unschedulable" and NO_ROOM.search(c.get("message") or "") for c in p["status"].get("conditions") or [])

    def more(self, waiting, free, size, now):
        uid = lambda p: p["metadata"]["uid"]   # noqa: E731
        self.waits = {uid(p): self.waits.get(uid(p), now) for p in waiting}
        self.room = {uid(p): self.room.get(uid(p), now) for p in waiting if any(fits(needs(p), f) for f in free.values())}
        self.vain = (self.vain & self.waits.keys()) | {u for u, since in self.room.items() if now - since >= IN_VAIN}
        ripe = sorted((needs(p) for p in waiting if now - self.waits[uid(p)] >= WAITS and uid(p) not in self.vain), reverse=True)
        old, new = [list(f) for f in free.values()], []
        for need in ripe:
            room = next((r for r in old + new if fits(need, r)), None)
            if room is None:
                if not size:
                    return 1   # how many it takes is known when there is one
                if not fits(need, size):
                    continue
                room = list(size)
                new.append(room)
            take(need, room)
        return len(new)

    def less(self, here, on, free, total, budgets, local, now):
        used = lambda name: max(1 - f / t for f, t in list(zip(free[name], total[name]))[:2] if t)   # noqa: E731
        for name in sorted((n for n, since in self.idle.items() if now - since >= IDLE and not local.get(n)), key=lambda n: (used(n), n)):
            others, go = {n: list(f) for n, f in free.items() if n != name}, [p for p in on[name] if not on_its_node(p)]
            if all(self.can_move(p) for p in go) and all(self.moves(p, others, here) for p in sorted(go, key=needs, reverse=True)):
                spent = [b for b in budgets() if b.get("status", {}).get("disruptionsAllowed", 0) < 1] if go else []
                if not any(b["metadata"]["namespace"] == p["metadata"]["namespace"] and selects(b["spec"].get("selector"), p["metadata"].get("labels", {})) for b in spent for p in go):
                    return name
        return None

    @staticmethod
    def can_move(p):
        return bool(owned_by(p)) and p["metadata"].get("annotations", {}).get(STAY) != "false" and not picky(p)

    @staticmethod
    def moves(p, rooms, here):
        need, wants = needs(p), p["spec"].get("nodeSelector") or {}
        for name, room in rooms.items():
            if fits(need, room) and wants.items() <= here[name]["metadata"].get("labels", {}).items():
                take(need, room)
                return True
        return False


class Agent:
    def __init__(self, conf, version):
        self.conf, self.version = conf, version
        self.drains = {}    # name -> the running kubectl
        self.drained = set()
        self.masters = set()   # of those to drain
        self.leave = {}     # masters that are drained -> when that was heard first
        self.going = {}     # nodes without a server that still have volumes -> since when
        self.scale, self.size = None, None   # when the number of workers follows the pods; `size` is what CloudX remembers
        self.told = {}      # uid of a service -> what its event said

    def ask(self, body):
        req = urllib.request.Request(self.conf["url"] + "/agent/sync", json.dumps(body).encode(), {
            "Content-Type": "application/json", "X-Cluster-Agent": self.conf["token"]})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)

    def step(self):
        """False when there is a newer version of this program."""
        me = socket.gethostname().lower()
        try:
            all_nodes, local = items("/api/v1/nodes"), volumes()
            seen, left = nodes(all_nodes, local)
            services = sorted((s for s in items("/api/v1/services") if s["spec"].get("type") == "LoadBalancer" and not s["spec"].get("loadBalancerClass")
                               and not s["metadata"].get("deletionTimestamp")), key=lambda s: s["metadata"].get("creationTimestamp") or "")
            more = {"services": wanted(services)}

        except Exception:
            if self.ask({"node": me, "nodes": None}).get("leaving"):   # a master that goes hears it although K3s is down there
                stay_down()
            raise
        if self.scale:
            try:
                more["scale"] = self.scale.look(all_nodes, items("/api/v1/pods"), lambda: items("/apis/policy/v1/poddisruptionbudgets"), local, self.size, time.monotonic())
            except Exception as exc:   # nodes that go must not wait for it
                print("pods:", type(exc).__name__, exc, flush=True)
        for name, p in list(self.drains.items()):
            if p.poll() is not None:
                del self.drains[name]
                if p.returncode == 0 or name in self.masters:
                    self.drained.add(name)   # a worker is tried again for as long as it is asked for, a master had its time
        todo = self.ask({"node": me, "nodes": seen, **more, "emptied": sorted(self.drained & self.masters),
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
        attached = {a["spec"]["nodeName"] for a in items("/apis/storage.k8s.io/v1/volumeattachments")} if todo["forget"] else set()
        self.going = {name: since for name, since in self.going.items() if name in todo["forget"]}
        for name in todo["forget"]:
            if name in attached and time.monotonic() - self.going.get(name, time.monotonic()) < 120:
                if name not in self.going:   # else Kubernetes waits six minutes: the node might still write to them
                    print("no server any more:", name, flush=True)
                    kubectl("taint", "node", name, "node.kubernetes.io/out-of-service=nodeshutdown:NoExecute", "--overwrite")
                    self.going[name] = time.monotonic()
                continue
            print("forget", name, flush=True)
            kubectl("delete", "node", name, "--ignore-not-found", "--wait=false")
        self.scale = todo.get("scale") and (self.scale or Scale())
        self.size = (todo.get("scale") or {}).get("size")
        for s in services:
            if s["metadata"]["uid"] in (known := todo.get("services") or {}):
                try:
                    self.tell(s, **known[s["metadata"]["uid"]])
                except Exception as exc:   # it can be gone by now
                    print("service", s["metadata"]["name"], type(exc).__name__, exc, flush=True)
        return True

    def tell(self, service, address, reason):
        meta = service["metadata"]
        have = [i.get("ip") for i in service.get("status", {}).get("loadBalancer", {}).get("ingress") or []]
        if have != [address] * bool(address):
            print("address of", meta["namespace"], meta["name"], address, flush=True)
            kube("PATCH", f"{path_of(meta)}/{meta['name']}/status", {"status": {"loadBalancer": {"ingress": [{"ip": address}] if address else []}}})
        if reason and self.told.get(meta["uid"]) != reason:   # `kubectl describe` shows it
            at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            kube("POST", path_of(meta, "events"), {
                "metadata": {"generateName": f"{meta['name']}.", "namespace": meta["namespace"]}, "type": "Warning", "reason": "LoadBalancer", "message": reason[:1000],
                "involvedObject": {"apiVersion": "v1", "kind": "Service", "namespace": meta["namespace"], "name": meta["name"], "uid": meta["uid"]},
                "source": {"component": "cloudx"}, "firstTimestamp": at, "lastTimestamp": at, "count": 1})
        self.told[meta["uid"]] = reason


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
