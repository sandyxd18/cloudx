from __future__ import annotations

import datetime
import json
import logging
from types import SimpleNamespace

import pytest

from services.k8s_engine_worker.app import main as w

JT, AT, GT, IT = "jointoken_0123456", "admintoken_0123456", "agenttoken_0123456", "internal_0123456789"


def cluster(status="CREATING", nodes=None, workers=1, master_ip=None, age=10):
    created = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=age)).replace(tzinfo=None).isoformat()
    lb = {"lb_id": "lb-1", "pool_id": "pool-1", "api_address": "10.0.0.99", "public_address": None} if nodes else dict.fromkeys(("lb_id", "pool_id", "api_address", "public_address"))
    return {**lb, "master_count": 1, "master_serial": 1 if nodes else 0, "floating_network": None, "template_id": "tpl-1", "next": None, "id": "cls-1234567890ab", "name": "c1", "worker_count": workers, "network_id": "net-1", "project_id": "p1", "status": status,
            "master_ip": master_ip, "created_at": created, "nodes": nodes or [], "key_id": "key-1", "agent": True, "image": "img-t", "master_flavor": "big", "worker_flavor": "mid"}


def n(role, sid, ready=False, ip=None, nid=None):
    return {"id": nid or f"node-{sid}", "server_id": sid, "role": role, "ready": ready, "ip": ip, "name": f"c1-7890ab-{sid}",
            "template_id": "tpl-1", "replace": False, "drained": False, "drain_since": None, "kube_ready": True if ready else None}


class Env:
    def __init__(self, mp):
        self.clusters, self.calls, self.fail_create, self.fail_delete, self.seq = [], [], False, set(), 0
        self.gone = set()
        self.busy = set()  # servers compute-api answers 409 for (MIGRATING, e.g. during `host drain`)
        self.sgs = {}  # security groups networking-api knows: name -> id
        self.sg_rules_fail = False  # networking-api answers 500 for a rule
        self.named, self.server_status, self.answer = {}, "BUILD", None  # servers by name; what POST /servers answers instead
        self.lbs, self.members, self.groups, self.monitor = [], {}, set(), False   # what the load balancer service and compute know
        self.vip, self.fip, self.lb_answer = "10.0.0.99", None, None
        mp.setenv("LOAD_BALANCER_API_URL", "http://lb.test:8008")
        self.sg_in_use = False  # networking-api answers 409 for a delete (ports still use the group)
        mp.setenv("INTERNAL_TOKEN", IT)
        mp.setenv("NETWORKING_API_URL", "http://networking.test:8001")
        mp.setenv("K8S_ENGINE_API_URL", "http://k8s-engine.test:8015")
        mp.setenv("COMPUTE_API_URL", "http://compute.test:8003")
        w.CALLBACK_URL = "http://172.17.0.1:8015"
        self.tokens = {"join": JT, "admin": AT, "agent": GT}
        mp.setattr(w, "fetch_passphrase", lambda key: json.dumps(self.tokens) if self.tokens else self.no_key(key))
        mp.setattr(w.requests, "get", self.get)
        mp.setattr(w.requests, "post", self.post)
        mp.setattr(w.requests, "delete", self.delete)

    @staticmethod
    def no_key(key):
        raise RuntimeError(f"key-manager unreachable while reading key {key}")

    @staticmethod
    def _r(code, body=None):
        def raise_for_status():
            if code >= 400:
                raise RuntimeError(f"HTTP {code}")
        return SimpleNamespace(status_code=code, json=lambda: body, raise_for_status=raise_for_status)

    def _sg_name(self, ref):
        """networking-api finds a group by name or id."""
        return next((name for name, sg_id in self.sgs.items() if ref in (name, sg_id)), None)

    def lb(self, method, url, json=None):
        self.calls.append((method, url, json))
        path = url.split(":8008", 1)[1]
        if self.lb_answer and (r := self.lb_answer(method, path)):
            return r
        if path.startswith("/load-balancers?"):
            return self._r(200, {"load_balancers": self.lbs})
        if (method, path) == ("POST", "/load-balancers"):
            self.lbs.append({"id": "lb-1", "name": json["name"], "vip_address": self.vip, "vip_floating_ip": self.fip, "provisioning_status": "ACTIVE", "listeners": [], "pools": []})
            return self._r(201, self.lbs[0])
        if method == "DELETE" and path.startswith("/load-balancers/"):
            return self._r(200, {"status": "deleted"}) if self.lbs else self._r(404)
        if path.endswith("/listeners"):
            if method == "POST":
                self.lbs[0]["listeners"].append({"id": "ls-1"})
                return self._r(201, {"id": "ls-1"})
            return self._r(200, {"listeners": self.lbs[0]["listeners"]})
        if path.startswith("/pools?"):
            return self._r(200, {"pools": self.lbs[0]["pools"]})
        if path == "/listeners/ls-1/pools":
            self.lbs[0]["pools"].append({"id": "pool-1"})
            return self._r(201, {"id": "pool-1"})
        if path == "/pools/pool-1/health-monitors":
            had, self.monitor = self.monitor, True
            return self._r(409, {"detail": "has one"}) if had else self._r(201, {})
        if path == "/pools/pool-1/members":
            if method == "POST":
                self.members[json["instance_id"]] = json["address"]
                return self._r(201, {})
            return self._r(200, {"members": [{"id": i, "instance_id": i, "protocol_port": 6443} for i in self.members]})
        if method == "DELETE" and path.startswith("/pools/pool-1/members/"):
            del self.members[path.rsplit("/", 1)[-1]]
            return self._r(204)
        raise AssertionError((method, url))

    def get(self, url, **k):
        if ":8008/" in url:
            return self.lb("GET", url)
        if "/server-groups/" in url:
            return self._r(200 if url.rsplit("/", 1)[-1] in self.groups else 404, {})
        if "/networks/" in url or "/subnets/" in url:
            self.calls.append(("GET", url, None))
        if url.endswith("/networks/net-1"):
            return self._r(200, {"id": "net-1", "subnets": ["sub-4", "sub-6"]})
        if "/servers/" in url:
            sid = self.named.get(url.rsplit("/", 1)[-1])
            return self._r(200, {"id": sid, "status": self.server_status}) if sid else self._r(404)
        if url.endswith("/subnets/sub-4"):
            return self._r(200, {"cidr": "10.0.0.0/24", "ip_version": 4})
        if url.endswith("/subnets/sub-6"):
            return self._r(200, {"cidr": "fd00:1::/64", "ip_version": 6})
        if "/security-groups/" in url:
            self.calls.append(("GET", url, None))
            name = self._sg_name(url.rsplit("/", 1)[-1])
            return self._r(200, {"id": self.sgs[name], "name": name}) if name else self._r(404)
        return self._r(200, self.clusters)

    def post(self, url, json=None, **k):
        if ":8008/" in url:
            return self.lb("POST", url, json)
        if url.endswith("/server-groups"):
            self.groups.add(json["name"])
        self.calls.append(("POST", url, json))
        if url.endswith("/security-groups"):
            self.sgs[json["name"]] = f"sg-{len(self.sgs) + 1}"
            return self._r(201, {"id": self.sgs[json["name"]], "name": json["name"]})
        if url.endswith("/rules"):
            return self._r(500) if self.sg_rules_fail else self._r(201, {})
        if url.endswith("/servers"):
            if self.answer:
                return self.answer()
            if self.fail_create:
                return self._r(500)
            self.seq += 1
            return self._r(201, {"id": f"srv-{self.seq}"})
        return self._r(201 if url.endswith("/nodes") else 200, {})

    def delete(self, url, **k):
        if ":8008/" in url:
            return self.lb("DELETE", url)
        self.calls.append(("DELETE", url, None))
        if "/server-groups/" in url:
            self.groups.discard(url.rsplit("/", 1)[-1])
        sid = url.rsplit("/", 1)[-1]
        if "/security-groups/" in url:
            name = self._sg_name(sid)
            if not name:
                return self._r(404)
            if self.sg_in_use:
                return self._r(409)
            del self.sgs[name]
            return self._r(200, {})
        return self._r(500 if sid in self.fail_delete else 404 if sid in self.gone else 409 if sid in self.busy else 204)

    def of(self, method, suffix):
        return [c for c in self.calls if c[0] == method and c[1].endswith(suffix)]

    def servers(self):
        return self.of("POST", "/servers")


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(w, "_unanswered", set())
    return Env(monkeypatch)


def test_master_first_with_exact_payload_then_node_recorded(env):
    env.clusters = [cluster()]
    w.tick()
    (_, _, body), = env.servers()
    assert set(body) == {"name", "image", "flavor", "network", "user_data", "security_groups"}
    assert body["name"] == "c1-7890ab-master-1"
    assert body["network"] == "net-1" and body["flavor"] == "big" and body["image"] == "img-t"
    assert "k3s server" in body["user_data"] and all(t in body["user_data"] for t in (JT, AT, GT))
    (_, _, rec), = env.of("POST", "/nodes")
    assert rec == {"server_id": "srv-1", "role": "master", "name": "c1-7890ab-master-1", "number": 1, "template_id": "tpl-1"}
    assert len(env.servers()) == 1  # no worker before the master is ready


def test_no_duplicate_master_when_already_recorded(env):
    env.clusters = [cluster(nodes=[n("master", "srv-1")])]
    w.tick(); w.tick()
    assert env.servers() == []


def test_workers_only_after_master_ready_and_only_missing_ones(env):
    env.clusters = [cluster(nodes=[n("master", "srv-1", ready=False)], workers=2)]
    w.tick()
    assert env.calls == []  # no VM and no ERROR status while the master boots
    env.members = {"srv-1": "10.0.0.5"}
    env.clusters = [cluster(nodes=[n("master", "srv-1", True, "10.0.0.5"), n("worker", "srv-2")], workers=2, master_ip="10.0.0.5")]
    w.tick()
    (_, _, body), = env.servers()
    assert "https://10.0.0.99:6443" in body["user_data"] and body["name"].endswith("-worker-2") and (body["flavor"], body["image"]) == ("mid", "img-t")
    assert JT in body["user_data"] and AT not in body["user_data"] and GT not in body["user_data"]   # a worker is not the master


def test_active_only_when_everything_ready(env):
    ms = n("master", "srv-1", True, "10.0.0.5")
    env.clusters = [cluster(nodes=[ms, n("worker", "srv-2", False)], master_ip="10.0.0.5")]
    w.tick()
    assert env.of("POST", "/status") == []
    env.clusters = [cluster(nodes=[ms, n("worker", "srv-2", True, "10.0.0.6")], master_ip="10.0.0.5")]
    w.tick()
    assert env.of("POST", "/status")[0][2]["status"] == "ACTIVE"


def test_timeout_becomes_error(env):
    env.clusters = [cluster(age=w.READY_TIMEOUT + 5)]
    w.tick()
    assert env.servers() == []
    assert env.of("POST", "/status")[0][2] == {"status": "ERROR", "status_reason": "timeout waiting for nodes"}


def test_create_failure_sets_error_and_removes_existing_vms(env):
    env.clusters = [cluster(nodes=[n("master", "srv-m", True, "10.0.0.5")], master_ip="10.0.0.5", workers=1)]
    env.fail_create = True
    w.tick()
    assert env.of("POST", "/status")[0][2]["status"] == "ERROR"
    assert env.of("DELETE", "/servers/srv-m")


def test_unrecordable_vm_is_removed(env, monkeypatch):
    env.clusters = [cluster()]
    real = env.post
    monkeypatch.setattr(w.requests, "post", lambda url, json=None, **k: env._r(500) if url.endswith("/nodes") else real(url, json=json, **k))
    w.tick()
    assert env.of("DELETE", "/servers/srv-1")


def test_scale_up_down_and_active(env):
    ms = n("master", "srv-m", True, "10.0.0.5")
    ws = [n("worker", "srv-w1", True, "10.0.0.6", "node-w1"), n("worker", "srv-w2", True, "10.0.0.7", "node-w2")]
    env.clusters = [cluster("SCALING", [ms] + ws, workers=3, master_ip="10.0.0.5")]
    w.tick()
    assert len(env.servers()) == 1 and env.servers()[0][2]["name"].endswith("-worker-3")
    env.calls.clear()
    ws[1]["drained"] = True
    env.clusters = [cluster("SCALING", [ms] + ws, workers=1, master_ip="10.0.0.5")]
    w.tick()
    assert env.of("DELETE", "/servers/srv-w2") and not env.of("DELETE", "/servers/srv-w1")
    assert env.of("DELETE", "/nodes/node-w2")
    env.calls.clear()
    env.clusters = [cluster("SCALING", [ms, ws[0]], workers=1, master_ip="10.0.0.5")]
    w.tick()
    assert env.of("POST", "/status")[0][2]["status"] == "ACTIVE"


def test_the_worker_that_is_not_needed_goes_first(env):
    m, workers = n("master", "srv-m", True, "10.0.0.5"), [n("worker", f"srv-w{i}", True) for i in range(1, 4)]
    workers[0] |= {"surplus": True, "drained": True}
    env.clusters = [cluster(status="SCALING", nodes=[m, *workers], workers=2, master_ip="10.0.0.5")]
    w.tick()
    assert [c[1].rsplit("/", 1)[-1] for c in env.calls if c[0] == "DELETE" and "/servers/" in c[1]] == ["srv-w1"]


def test_every_node_of_a_new_cluster_is_in_the_group_of_its_services(env):
    env.clusters = [{**cluster(), "service_lb": True}]
    w.tick()
    ((_, _, body),) = env.servers()
    assert body["security_groups"] == [env.sgs["k8s-cls-1234567890ab"], env.sgs["k8s-cls-1234567890ab-services"]]
    assert '"disable": ["traefik", "servicelb"]' in json.loads(json.dumps(body["user_data"])).replace('\\"', '"')


def test_scale_down_to_zero_then_up_again(env):
    ms = n("master", "srv-m", True, "10.0.0.5")
    env.clusters = [cluster("SCALING", [ms, {**n("worker", "srv-w1", True, "10.0.0.6", "node-w1"), "drained": True}], workers=0, master_ip="10.0.0.5")]
    w.tick()
    assert env.of("DELETE", "/servers/srv-w1")
    env.calls.clear()
    env.clusters = [cluster("SCALING", [ms], workers=2, master_ip="10.0.0.5")]
    w.tick()
    assert [c[2]["name"][-8:] for c in env.servers()] == ["worker-1", "worker-2"]


def scaling(nodes, workers, since=10, **more):
    at = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=since)).replace(tzinfo=None).isoformat()
    return {**cluster("SCALING", [n("master", "srv-m", True, "10.0.0.5")] + nodes, workers=workers, master_ip="10.0.0.5"), "scaling_since": at, **more}


def test_a_new_worker_gets_a_number_that_none_had_before(env):
    """K3s keeps the password of a node under its name: another server with that name does not get in."""
    env.clusters = [scaling([n("worker", "srv-w2", True)], workers=3, worker_serial=4)]
    w.tick()
    assert [c[2]["name"][-8:] for c in env.servers()] == ["worker-5", "worker-6"]
    assert [c[2] for c in env.of("POST", "/nodes")] == [
        {"server_id": f"srv-{i}", "role": "worker", "number": i + 4, "name": f"c1-7890ab-worker-{i + 4}", "template_id": "tpl-1"} for i in (1, 2)]


def test_a_scale_that_takes_too_long_ends_with_the_workers_that_joined(env):
    nodes = [n("worker", "srv-w1", True), n("worker", "srv-w2", False), n("worker", "srv-w3", False)]
    env.clusters = [scaling(nodes, workers=3, since=w.READY_TIMEOUT + 5)]
    env.busy = {"srv-w3"}   # is being migrated: it stays, and is tried again
    w.tick()
    assert env.of("DELETE", "/servers/srv-w2") and env.of("DELETE", "/nodes/node-srv-w2") and not env.of("DELETE", "/servers/srv-w1")
    assert not env.of("DELETE", "/nodes/node-srv-w3") and env.of("POST", "/status") == [] and env.servers() == []
    env.calls.clear(), env.busy.clear()
    env.clusters = [scaling([nodes[0], nodes[2]], workers=3, since=w.READY_TIMEOUT + 5)]
    w.tick()
    assert env.of("DELETE", "/servers/srv-w3")
    assert [c[2] for c in env.of("POST", "/status")] == [{"status": "ACTIVE", "status_reason": "scaling failed: timeout waiting for nodes", "count_workers": True}]


@pytest.mark.parametrize("since, workers", [(w.READY_TIMEOUT - 60, 2), (w.READY_TIMEOUT + 60, 1)])
def test_no_timeout_for_a_scale_that_goes_on_or_only_removes(env, since, workers):
    env.clusters = [scaling([n("worker", "srv-w1", True), n("worker", "srv-w2", False)], workers=workers, since=since)]
    w.tick()
    assert env.of("POST", "/status") == [] and len(env.of("DELETE", "/servers/srv-w2")) == 2 - workers


def test_a_scale_that_is_done_late_is_done(env):
    env.clusters = [scaling([n("worker", "srv-w1", True)], workers=1, since=w.READY_TIMEOUT + 60)]
    w.tick()
    assert [c[2] for c in env.of("POST", "/status")] == [{"status": "ACTIVE", "status_reason": ""}]


TIMEOUT = "timeout waiting for nodes"


@pytest.mark.parametrize("ready, workers, reason, status", [
    ((True, True), 1, TIMEOUT, "ACTIVE"),
    ((True, True), 2, TIMEOUT, "SCALING"),   # the master was so late that not every worker was made
    ((True,), 0, TIMEOUT, "ACTIVE"),
    ((True, False), 1, TIMEOUT, None),
    ((False,), 1, TIMEOUT, None),
    ((), 1, TIMEOUT, None),
    ((True, True), 1, "413 Quota exceeded: max_instances", None),   # its servers were deleted
])
def test_a_cluster_whose_nodes_come_after_the_timeout_goes_on(env, ready, workers, reason, status):
    nodes = [n("worker" if i else "master", f"srv-{i}", r, f"10.0.0.{i + 5}") for i, r in enumerate(ready)]
    env.clusters = [{**cluster("ERROR", nodes, workers=workers, master_ip="10.0.0.5", age=w.READY_TIMEOUT + 60), "status_reason": reason}]
    w.tick()
    assert [c[2] for c in env.of("POST", "/status")] == ([{"status": status, "status_reason": ""}] if status else [])


def test_delete_removes_every_vm_before_the_row(env):
    env.clusters = [cluster("DELETING", [n("master", "srv-m"), n("worker", "srv-w")])]
    w.tick()
    kinds = [c[1].rsplit("/", 1)[-1] for c in env.calls if c[0] == "DELETE"]
    assert kinds == ["srv-m", "srv-w", "lb-1", "k8s-cls-1234567890ab", "cls-1234567890ab"]  # the load balancer and the security group go between


def test_delete_during_creating_leaves_no_vm_and_failure_keeps_the_row(env):
    env.clusters = [cluster("DELETING", [n("master", "srv-m")])]
    env.fail_delete = {"srv-m"}
    w.tick()
    assert not env.of("DELETE", "/clusters/cls-1234567890ab")


def test_idle_cluster_makes_no_compute_calls(env):
    env.clusters = [cluster("ACTIVE", [n("master", "srv-m", True, "10.0.0.5")], workers=0, master_ip="10.0.0.5")]
    w.tick(); w.tick()
    assert env.calls == []


def test_tokens_never_logged(env, caplog):
    caplog.set_level(logging.DEBUG)
    env.fail_create = True
    env.clusters = [cluster()]
    w.tick()
    assert JT not in caplog.text and AT not in caplog.text and IT not in caplog.text


def test_vm_already_gone_is_not_an_error(env):
    env.gone = {"srv-m"}
    env.clusters = [cluster("DELETING", [n("master", "srv-m")])]
    w.tick()
    assert env.of("DELETE", "/clusters/cls-1234567890ab")


# --- a node VM that is MIGRATING answers 409: it is retried on the next reconcile, the others still go ----------

def test_delete_retries_a_migrating_vm_on_the_next_tick_and_keeps_the_cluster_row(env, caplog):
    env.busy = {"srv-m"}
    env.clusters = [cluster("DELETING", [n("master", "srv-m"), n("worker", "srv-w")])]

    with caplog.at_level(logging.INFO, logger="k8s-engine-worker"):
        w.tick()

    assert env.of("DELETE", "/servers/srv-w")                    # the other VM still goes this tick
    assert not env.of("DELETE", "/clusters/cls-1234567890ab")    # the cluster row waits for the busy VM
    assert "reconcile failed" not in caplog.text                 # not an error: a migration is in progress

    env.busy, env.calls = set(), []
    env.gone = {"srv-w"}
    w.tick()

    assert env.of("DELETE", "/servers/srv-m") and env.of("DELETE", "/clusters/cls-1234567890ab")


def test_scale_down_keeps_the_node_record_of_a_migrating_vm(env):
    env.busy = {"srv-w2"}
    env.clusters = [cluster("SCALING", [n("master", "srv-m", True, "10.0.0.5"), n("worker", "srv-w1", True),
                                        {**n("worker", "srv-w2", True), "drained": True}], workers=1, master_ip="10.0.0.5")]

    w.tick()

    assert env.of("DELETE", "/servers/srv-w2")
    assert not env.of("DELETE", "/nodes/node-srv-w2")            # retried on the next tick


def test_a_vm_that_stays_busy_is_warned_about_each_pass(env, caplog):
    env.busy = {"srv-m"}
    env.clusters = [cluster("DELETING", [n("master", "srv-m")])]

    with caplog.at_level(logging.INFO, logger="k8s-engine-worker"):
        w.tick()
        w.tick()

    busy = [r for r in caplog.records if "srv-m" in r.getMessage()]
    assert [r.levelname for r in busy] == ["WARNING", "WARNING"]   # once per VM per pass


# --- the cluster's own security group ---------------------------------------------------------------------------------
SG = "k8s-cls-1234567890ab"


def test_every_vm_gets_the_clusters_security_group_which_is_made_once(env):
    env.clusters = [cluster(workers=2)]
    w.tick()                                   # master
    env.clusters = [cluster(nodes=[n("master", "srv-1", ready=True, ip="10.0.0.5")], workers=2, master_ip="10.0.0.5")]
    w.tick()                                   # both workers

    assert [b["security_groups"] for _, _, b in env.servers()] == [["sg-1"]] * 3
    assert len(env.of("POST", "/security-groups")) == 1
    assert env.sgs == {SG: "sg-1"}


def test_the_security_group_lets_its_own_members_in_and_keeps_ssh_and_icmp(env):
    env.clusters = [cluster()]
    w.tick()

    rules = [b for _, u, b in env.calls if u.endswith("/security-groups/sg-1/rules") or u.endswith("/rules")]
    # the nodes talk to each other on every port (k3s 6443, kubelet, flannel); the rule names the group itself, so a
    # server of the same network that is not a node stays out
    assert {"direction": "ingress", "protocol": "any", "remote_group_id": "sg-1"} in rules
    # the load balancer passes on the addresses of its clients, and checks the masters from the subnet
    assert {"direction": "ingress", "protocol": "tcp", "port_min": 6443, "port_max": 6443, "remote_ip_prefix": "10.0.0.0/24"} in rules
    assert {"direction": "ingress", "protocol": "tcp", "port_min": 22, "port_max": 22, "remote_ip_prefix": "0.0.0.0/0"} in rules
    assert {"direction": "ingress", "protocol": "icmp", "remote_ip_prefix": "0.0.0.0/0"} in rules
    assert len(rules) == 4


def test_with_a_floating_ip_the_api_is_open(env):
    env.clusters, env.fip = [{**cluster(), "floating_network": "ext"}], "172.16.0.9"
    w.tick()

    assert not any("/networks/" in u or "/subnets/" in u for _, u, _ in env.calls)
    assert {"direction": "ingress", "protocol": "tcp", "port_min": 6443, "port_max": 6443, "remote_ip_prefix": "0.0.0.0/0"} in [b for _, u, b in env.calls if u.endswith("/rules")]
    assert env.of("POST", "/load-balancers")[0][2]["floating_network"] == "ext"
    assert '"tls-san\\": [\\"10.0.0.99\\", \\"172.16.0.9\\"]' in env.servers()[0][2]["user_data"]


def test_an_existing_security_group_is_reused_without_new_rules(env):
    env.sgs = {SG: "sg-existing"}
    env.clusters = [cluster()]
    w.tick()

    assert env.of("POST", "/security-groups") == [] and env.of("POST", "/rules") == []
    assert env.servers()[0][2]["security_groups"] == ["sg-existing"]


def test_a_group_whose_rules_cannot_be_made_is_removed_and_no_vm_is_created(env):
    env.sg_rules_fail = True
    env.clusters = [cluster()]
    w.tick()

    assert env.servers() == []
    assert env.sgs == {}                                   # no half-made group is left to be reused without its rules
    status = [b for _, u, b in env.calls if u.endswith("/status")]
    assert status and status[-1]["status"] == "ERROR"


def test_deleting_a_cluster_removes_its_security_group_after_the_vms_and_before_the_row(env):
    env.sgs = {SG: "sg-1"}
    env.clusters = [cluster(status="DELETING", nodes=[n("master", "srv-1"), n("worker", "srv-2")])]
    w.tick()

    order = [(m, u.rsplit("/", 1)[-1]) for m, u, _ in env.calls if m == "DELETE"]
    assert order == [("DELETE", "srv-1"), ("DELETE", "srv-2"), ("DELETE", "lb-1"), ("DELETE", SG), ("DELETE", "cls-1234567890ab")]
    assert env.sgs == {}


def test_a_security_group_still_in_use_keeps_the_row_for_the_next_tick(env):
    env.sgs = {SG: "sg-1"}
    env.sg_in_use = True
    env.clusters = [cluster(status="DELETING", nodes=[n("master", "srv-1")])]
    w.tick()

    assert not any(u.endswith("/cls-1234567890ab") for m, u, _ in env.calls if m == "DELETE")   # row kept
    env.sg_in_use = False
    w.tick()
    assert env.sgs == {} and any(u.endswith("/cls-1234567890ab") for m, u, _ in env.calls if m == "DELETE")


def test_a_cluster_made_before_security_groups_existed_is_deleted_as_before(env):
    env.clusters = [cluster(status="DELETING", nodes=[n("master", "srv-1")])]     # no group in networking-api
    w.tick()

    assert any(u.endswith("/cls-1234567890ab") for m, u, _ in env.calls if m == "DELETE")


def test_a_cluster_without_a_project_skips_the_security_group(env):
    old = cluster(status="DELETING", nodes=[n("master", "srv-1")])
    old["project_id"] = None
    env.clusters = [old]
    w.tick()

    assert not any("/security-groups/" in u for _, u, _ in env.calls)
    assert any(u.endswith("/cls-1234567890ab") for m, u, _ in env.calls if m == "DELETE")


# ---- what fails for a moment, and what is refused ----

def _http(code, detail=None):
    def answer():
        r = w.requests.Response()
        r.status_code, r._content = code, b'{"detail": "%s"}' % (detail or "").encode()
        return r
    return answer


def _away(kind):
    def answer():
        raise kind("away")
    return answer


@pytest.mark.parametrize("answer", [_http(503), _http(502), _http(504), _away(w.requests.ConnectionError), _away(w.requests.Timeout)])
@pytest.mark.parametrize("status", ["CREATING", "SCALING"])
def test_a_service_that_is_away_for_a_moment_does_not_end_a_cluster(env, answer, status):
    env.clusters = [cluster(status, nodes=[n("master", "srv-1", True, "10.0.0.5")], master_ip="10.0.0.5")]
    env.answer = answer
    w.tick()
    assert env.of("POST", "/status") == [] and [c for c in env.calls if c[0] == "DELETE"] == []
    env.answer = None
    w.tick()
    assert len(env.of("POST", "/nodes")) == 1


def test_a_server_that_was_made_although_the_answer_got_lost_is_taken(env):
    env.clusters = [cluster()]
    env.answer = _away(w.requests.Timeout)
    w.tick()
    env.answer, env.named = None, {"c1-7890ab-master-1": "srv-9"}
    w.tick()
    assert len(env.servers()) == 1 and env.of("POST", "/nodes")[0][2] == {"server_id": "srv-9", "role": "master", "name": "c1-7890ab-master-1", "number": 1, "template_id": "tpl-1"}


@pytest.mark.parametrize("known,status", [(True, "ACTIVE"), (False, "DELETED"), (False, "ERROR"), (False, "DELETING")])
def test_a_server_that_goes_or_is_known_is_not_taken(env, monkeypatch, known, status):
    env.clusters = [cluster("SCALING", nodes=[n("master", "srv-1", True, "10.0.0.5"), *([n("worker", "srv-9", True)] if known else [])], master_ip="10.0.0.5", workers=2 if known else 1)]
    monkeypatch.setattr(w, "_unanswered", {f"c1-7890ab-worker-{2 if known else 1}"})
    env.named, env.server_status = {f"c1-7890ab-worker-{2 if known else 1}": "srv-9"}, status
    w.tick()
    assert len(env.servers()) == 1


def test_a_creation_that_is_refused_says_why(env):
    env.clusters = [cluster()]
    env.answer = _http(413, "Quota exceeded: max_instances")
    w.tick()
    [_, (_, _, body)] = env.of("POST", "/status")   # the first is about the load balancer
    assert body["status"] == "ERROR" and "Quota exceeded: max_instances" in body["status_reason"]


def test_a_scale_that_is_refused_goes_back_to_what_there_is(env):
    env.clusters = [cluster("SCALING", nodes=[n("master", "srv-1", True, "10.0.0.5"), n("worker", "srv-2", True)], master_ip="10.0.0.5", workers=5)]
    env.answer = _http(413, "Quota exceeded: max_instances")
    w.tick()
    [(_, _, body)] = env.of("POST", "/status")
    assert body == {"status": "ACTIVE", "status_reason": "scaling failed: 413 Quota exceeded: max_instances", "count_workers": True}
    assert [c for c in env.calls if c[0] == "DELETE"] == []


# --- the template, the tokens and the drain -------------------------------------------------------------------------

def ago(seconds):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=seconds)).replace(tzinfo=None).isoformat()


def test_a_cluster_of_before_gets_workers_of_the_configuration(env):
    before = {"agent": False, "image": None, "master_flavor": None, "worker_flavor": None}
    env.clusters = [{**scaling([], workers=1), **before}]
    w.tick()
    (_, _, body), = env.servers()
    assert (body["flavor"], body["image"]) == (w.WORKER_FLAVOR, w.VM_IMAGE)


def test_tokens_in_the_database_are_moved_first(env):
    env.clusters = [{**cluster(), "key_id": None}, {**cluster("ACTIVE"), "id": "cls-active", "key_id": None}]
    w.tick()
    assert len(env.of("POST", "/seal")) == 2 and env.servers() == []


def test_a_cluster_that_is_deleted_needs_no_key(env):
    env.clusters = [{**cluster("DELETING", [n("master", "srv-m")]), "key_id": None}]
    w.tick()
    assert env.of("POST", "/seal") == [] and env.of("DELETE", "/servers/srv-m")


def test_an_older_api_service_is_waited_for(env):
    c = cluster()
    del c["key_id"]
    env.clusters = [c]
    w.tick()
    assert env.calls == []


def test_a_key_manager_that_is_away_does_not_end_a_cluster(env):
    env.tokens = None
    env.clusters = [cluster(nodes=[n("master", "srv-m", True, "10.0.0.5")], master_ip="10.0.0.5")]
    w.tick()
    assert env.of("POST", "/status") == [] and not env.of("DELETE", "/servers/srv-m") and env.servers() == []


def shrink(env, **node):
    env.calls.clear()
    env.clusters = [scaling([n("worker", "srv-w1", True), {**n("worker", "srv-w2", True), **node}], workers=1)]
    w.tick()
    return bool(env.of("POST", "/nodes/node-srv-w2/drain")), bool(env.of("DELETE", "/servers/srv-w2"))


def test_a_worker_is_emptied_before_it_goes(env):
    assert shrink(env) == (True, False)
    assert shrink(env, drain_since=ago(20)) == (False, False)
    assert shrink(env, drain_since=ago(20), drained=True) == (False, True)
    assert not env.of("DELETE", "/servers/srv-w1") and not env.of("POST", "/nodes/node-srv-w1/drain")


def test_a_node_leaves_the_load_balancers_before_its_pods_do(env, monkeypatch):
    svc = {"id": "svc-1", "lb_id": "lb-2", "floating_network": None, "gone": False, "applied": None, "rules": [], "spec": {"ports": [["TCP", 80, 30080]], "sources": [], "sticky": False, "on": None}}
    env.clusters = [{**cluster("SCALING", [n("master", "srv-m", True, "10.0.0.5"), n("worker", "srv-w1", True, "10.0.0.6"), n("worker", "srv-w2", True, "10.0.0.7")], workers=1), "service_lb": True, "services": [svc]}]
    monkeypatch.setattr(w, "_open", lambda *a: None)
    monkeypatch.setattr(w, "_serve", lambda c, s, members: env.calls.append(("SERVE", ",".join(sorted(members)), None)) or {"lb_id": "lb-2", "address": "10.0.0.9", "rules": []})
    w.tick()
    seen = [url.rsplit("/", 1)[-1] for method, url, _ in env.calls if method == "SERVE" or url.endswith("/drain")]
    assert seen == ["srv-m,srv-w1,srv-w2", "srv-m,srv-w1", "drain"]

    def refused(*a):
        raise RuntimeError("load balancer: 500")
    monkeypatch.setattr(w, "_serve", refused)
    env.calls.clear()
    svc["applied"], env.clusters[0]["nodes"][2]["drain_since"] = None, None
    w.tick()
    assert [c for c in env.calls if c[1].endswith("/drain")]   # it goes all the same


def test_a_drain_ends_after_five_minutes(env):
    assert shrink(env, drain_since=ago(290)) == (False, False) and shrink(env, drain_since=ago(310)) == (False, True)


def test_a_worker_that_never_joined_or_has_no_agent_goes_at_once(env):
    assert shrink(env, ready=False) == (False, True)
    env.calls.clear()
    env.clusters = [{**scaling([n("worker", "srv-w1", True)], workers=0), "agent": False}]
    w.tick()
    assert env.of("DELETE", "/servers/srv-w1") and not env.of("POST", "/nodes/node-srv-w1/drain")


def test_all_that_go_are_emptied_together(env):
    env.clusters = [scaling([n("worker", f"srv-w{i}", True) for i in range(3)], workers=0)]
    w.tick()
    assert len([c for c in env.calls if c[1].endswith("/drain")]) == 3
