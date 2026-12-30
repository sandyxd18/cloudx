"""Replicas through the API: the real agent program on each server and the real API. The engines, and the other services, are made up."""
import hashlib
import re
import threading
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from tests.database.test_database_api import VM, db  # noqa: F401
from tests.database.test_guest import OTHER, program
from tests.database.test_pitr import Logs

BLOCK = {**VM, "storage": "block", "size_gb": 5}


class Net(dict):
    """The databases that can be reached, by address."""


class Node(Logs):
    """An engine that keeps one number: how many changes it has."""

    def __init__(self, net, ip, changes=0):
        super().__init__()
        self.net, self.ip, self.changes, self.part, self.of, self.running, self.slots, self.cannot, self.stopped_by = net, ip, changes, "primary", None, True, [], None, None
        self.engine = "postgresql"

    def look(self):
        if not self.running:
            raise RuntimeError("connection refused")
        return super().look()

    def role(self):
        return self.part

    def begin(self, group):
        self.part, self.of = "replica", group["host"]

    def _source(self):
        s = self.net.get(self.of)
        return s if s and s.running and s.part == "primary" and self.name in s.slots else None

    def follow(self, group):
        assert self.part != "primary", "a primary with changes of its own"
        self.part, self.of, self.name, self.running = "replica", group["host"], group["name"], True

    def reached(self):
        return f"0/{self.changes:X}"

    def standing(self):
        if s := self._source():
            self.changes = s.changes
        return {"connected": bool(s), "position": f"0/{self.changes:X}", "lag": 0.0 if s else None, "error": None}

    def freeze(self, group):
        if self.cannot:
            raise program.Refused(self.cannot)
        if self.running:
            for n in self.net.values():
                if n.running and n.part == "replica" and n._source() is self:
                    n.changes = self.changes
        self.part, self.running = "frozen", False
        return f"0/{self.changes:X}"

    def lead(self, group):
        if self.part == "frozen":
            self.running = True
        elif self.part == "replica" and group.get("after") and int(group["after"][2:], 16) > self.changes:
            raise program.Refused("the replica did not get the last changes of the primary")
        self.part = "primary"

    def serve(self, replicas, group):
        self.slots = [r["name"] for r in replicas]
        return {"ready": self.slots, "lost": []}

    def trim(self, keep):
        self.keep = keep

    def off(self):
        self.running = False


@pytest.fixture
def c(db, monkeypatch, tmp_path):  # noqa: F811
    net, agents, real = Net(), {}, db.fake.call
    db.net, db.agents, db.servers, db.rules, db.pools, db.nodes, db.fail, db.lbs = net, agents, {}, {}, {}, {"n1", "n2"}, {}, {}
    db.silent = set()

    def step():
        for iid, a in list(agents.items()):
            if iid not in db.silent and net.get(a.db.ip) is a.db:
                a.step()
    db.step = step

    def ask(iid, token):
        def it(body, path="/sync"):
            r = db.request("GET" if body is None else "POST", f"/internal/db-agent/{iid}{path}", headers={"X-Database-Agent": token}, json=body)
            if r.status_code != 200:
                raise RuntimeError(f"{r.status_code} {r.text}")
            return r.json()
        return it

    def boot(sid, body):
        ud, ip = body["user_data"], f"10.0.0.{50 + len(db.servers)}"
        db.servers[sid] = {"id": sid, "status": "ACTIVE", "ip_address": ip, "host": sorted(db.nodes)[len(db.servers) % len(db.nodes)]}
        token, iid = re.search(r"X-Ready-Token: (\S+)'", ud).group(1), re.search(r"db-agent/([^/']+)/join'", ud).group(1)
        own = hashlib.sha256(sid.encode()).hexdigest()
        r = db.post(f"/internal/db-agent/{iid}/join", headers={"X-Ready-Token": token}, json={"hash": hashlib.sha256(own.encode()).hexdigest()})
        assert r.status_code == 200, r.text
        a = agents[iid] = program.Agent({"engine": "postgresql", "url": "", "token": own, "data": str(tmp_path)}, db.m.AGENT_VERSION)
        a.ask = ask(iid, own)
        a.db = net[ip] = Node(net, ip)
        if "agent.py replica" in ud:
            a.db.changes = 0
            program.join(a)

    def call(svc, method, path, body=None, ok=(200, 201, 202, 204)):
        key = f"{method} {svc}{path.split('?')[0]}"
        if why := next((v for k, v in db.fail.items() if key.startswith(k)), None):
            db.fake.calls.append((svc, method, path, body))
            raise db.m.provision.Failure(why)
        parts = path.split("?")[0].strip("/").split("/")
        if svc == "compute" and (method, path) == ("POST", "/servers"):
            got = real(svc, method, path, body, ok)
            boot(got["id"], body)
            return got
        if svc == "compute":
            db.fake.calls.append((svc, method, path, body))
            if path == "/internal/servers":
                return {"servers": list(db.servers.values())}
            if path == "/os-services":
                return {"services": [{"host": h, "forced_down": h in db.fail.get("forced", ())} for h in ("n1", "n2")]}
            s = db.servers.get(parts[1])
            if method == "DELETE":
                db.servers.pop(parts[1], None)
                net.pop(s["ip_address"], None)
                return {}
            if method == "POST" and parts[-1] == "stop":
                s["status"] = "SHUTOFF"
                net[s["ip_address"]].running = False
            return dict(s) if s else {"status": "DELETED"}
        if svc == "placement":
            now = datetime.utcnow().isoformat()
            return {"compute_nodes": [{"host": h, "last_seen": now} for h in db.nodes]}
        if svc == "net" and parts[-1] == "rules" and method == "POST":
            rid = f"r{len(db.fake.calls)}"
            db.fake.calls.append((svc, method, path, body))
            db.rules[rid] = (parts[1], body["direction"], body["remote_ip_prefix"])
            return {"id": rid}
        if svc == "net" and parts[0] == "security-group-rules":
            db.rules.pop(parts[1], None)
            return {}
        if svc == "net" and parts[0] == "security-groups" and method == "GET":
            return {"rules": [{"id": k, "direction": d, "remote_ip_prefix": p} for k, (g, d, p) in db.rules.items() if g == parts[1]]}
        if svc == "net" and parts[0] == "security-groups" and method == "DELETE":
            db.rules = {k: v for k, v in db.rules.items() if v[0] != parts[1]}
        if svc == "lb":
            db.fake.calls.append((svc, method, path, body))
            if parts[0] == "load-balancers" and len(parts) == 1:
                if method == "GET":
                    return {"load_balancers": [x for x in db.lbs.values() if f"name={x['name']}" in path]}
                n = f"lb{len(db.lbs) + 1}"
                db.lbs[n] = {"id": n, "name": body["name"], "vip_address": "10.0.0.9", "provisioning_status": "ACTIVE"}
                return db.lbs[n]
            if parts[0] == "load-balancers" and len(parts) == 2 and method == "DELETE":
                db.lbs.pop(parts[1])
                return {}
            if parts[-1] == "listeners":
                if parts[1] not in db.lbs:
                    if 404 in ok:
                        return None
                    raise RuntimeError("404 load balancer not found")
                return {"listeners": []} if method == "GET" else {"id": f"ls{body['protocol_port']}"}
            if parts[-1] == "pools":
                pid = parts[1].replace("ls", "pool")
                db.pools[pid] = set()
                return {"id": pid}
            if parts[0] == "pools":
                if parts[1] not in db.pools:
                    return None
                if method == "POST":
                    db.pools[parts[1]].add((body["instance_id"], body["address"], body["protocol_port"]))
                else:
                    db.pools[parts[1]] = {x for x in db.pools[parts[1]] if x[0] != parts[3]}
                return {}
        return real(svc, method, path, body, ok)
    monkeypatch.setattr(db.fake, "call", call)
    from time import monotonic
    monkeypatch.setattr(db.m.provision, "time", SimpleNamespace(monotonic=monotonic, sleep=lambda s: step()))
    monkeypatch.setattr(program, "own_secret", lambda e: {"password": "p", "hash": "SCRAM-SHA-256$4096:c2FsdA==$c3RvcmVk:c2VydmVy"})
    r = db.post("/instances", json=BLOCK)
    assert r.status_code == 201, r.text
    db.a = r.json()["id"]
    assert get(db, db.a)["status"] == "active", get(db, db.a)
    db.who_pw = r.json()["password"]
    return db


def get(c, iid):
    return c.get(f"/instances/{iid}").json()


def replica(c, name="r1", **more):
    r = c.post(f"/instances/{c.a}/replicas", json={"name": name, **more})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def node(c, iid):
    return c.agents[iid].db


def rounds(c, n=4):
    for _ in range(n):
        c.step()


def promote(c, iid, **body):
    return c.post(f"/instances/{iid}/promote", json=body)


def servers(c, pool):
    """Which instances get the connections of a pool."""
    by = {}
    with c.m.SessionLocal() as s:
        for i in s.query(c.m.Instance):
            by[i.server_id] = i.id
    return {by.get(x[0], x[0]) for x in c.pools[pool]}


def test_a_replica_is_made_from_a_copy_and_follows(c):
    node(c, c.a).changes = 7
    assert get(c, c.a)["role"] is None and get(c, c.a)["host"] == "10.0.0.50"
    r = c.post(f"/instances/{c.a}/replicas", json={"name": "r1"}).json()
    b = r["id"]
    assert "password" not in r
    rounds(c)
    i = get(c, b)
    assert (i["status"], i["role"], i["primary_id"], i["lag"], i["replication"]) == ("active", "replica", c.a, 0, "ok"), i
    assert node(c, b).changes == 7
    # the copy was made after the primary began to keep what the replica needs, and does not stay
    calls = [(s, m, p) for s, m, p, _ in c.fake.calls]
    assert any(p.endswith("/backup") for _, _, p in calls) and [p for s, m, p in calls if m == "DELETE" and p.startswith("/backups/bk")]
    # one on another node, and no secret in what the project can read
    made = [x[3] for x in c.fake.calls if x[2] == "/servers" and x[1] == "POST"][-1]
    assert made["apart_from"] == [next(iter(c.servers))] and "ALTER USER" not in made["user_data"] and "SCRAM" not in made["user_data"]
    p = get(c, c.a)
    assert p["role"] == "primary" and p["host"] == "10.0.0.9" and (p["port"], p["read_port"]) == (5432, 5433) and p["own_host"] == "10.0.0.50"
    assert servers(c, "pool5432") == {c.a} and servers(c, "pool5433") == {b}
    assert {(g, p) for g, d, p in c.rules.values() if p.endswith("/32")} == {("sg1", "10.0.0.51/32"), (_sg(c, b), "10.0.0.50/32")}


def _sg(c, iid):
    with c.m.SessionLocal() as s:
        return s.get(c.m.Instance, iid).sg_id


def test_what_is_not_possible(c):
    b = replica(c)
    rounds(c)
    for path in ("databases", "users"):
        r = c.post(f"/instances/{b}/{path}", json={"name": "toko"})
        assert r.status_code == 409 and "replica" in r.text
    assert c.post(f"/instances/{b}/backups", json={}).status_code == 409 and c.put(f"/instances/{b}/pitr", json={}).status_code == 409
    assert c.put(f"/instances/{b}/backup-schedule", json={"every_hours": 1, "keep": 1}).status_code == 409
    assert c.post(f"/instances/{b}/replicas", json={"name": "x"}).status_code == 409           # of a replica
    assert c.delete(f"/instances/{c.a}").status_code == 409                                     # it has a replica
    r = c.patch(f"/instances/{c.a}", json={"size_gb": 9})
    assert r.status_code == 409 and "r1" in r.text                                              # it would not have the room
    assert promote(c, c.a).status_code == 409
    replica(c, "r2")
    replica(c, "r3")
    assert c.post(f"/instances/{c.a}/replicas", json={"name": "r4"}).status_code == 409         # three at most
    c.who.update(OTHER)
    assert promote(c, b).status_code == 404 and c.get(f"/instances/{c.a}/replicas").status_code == 404


@pytest.mark.parametrize("extra", [{"storage": "local"}, {"backend": "container"}])
def test_only_a_vm_with_block_storage(c, extra):
    body = {**VM, "name": "other", **extra}
    with c.m.SessionLocal() as s:
        s.add(c.m.Instance(id="i-other", project_id="p1", status="active", **{k: v for k, v in body.items() if k in ("name", "engine", "backend", "network_id", "storage")} | {"storage": "local"}))
        s.commit()
    assert c.post("/instances/i-other/replicas", json={"name": "x"}).status_code == 422


def test_it_counts_for_the_quota(c, monkeypatch):
    monkeypatch.setattr(c.m.requests, "get", lambda *a, **k: SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"max_databases": 1}))
    r = c.post(f"/instances/{c.a}/replicas", json={"name": "r1"})
    assert r.status_code == 413


def test_a_change_of_roles(c):
    b = replica(c)
    d = replica(c, "r2")
    c.put(f"/instances/{c.a}/backup-schedule", json={"every_hours": 6, "keep": 3})
    rounds(c)
    node(c, c.a).changes = 41
    assert promote(c, b).status_code == 202
    assert get(c, b)["replication"] == "promoting" and c.post(f"/instances/{c.a}/databases", json={"name": "x"}).status_code == 409
    rounds(c, 6)
    p, old, other = get(c, b), get(c, c.a), get(c, d)
    assert (p["role"], p["primary_id"], p["host"], p["read_port"]) == ("primary", None, "10.0.0.9", 5433)
    assert (old["role"], old["primary_id"], old["replication"]) == ("replica", b, "ok") and (other["primary_id"], other["replication"]) == (b, "ok")
    assert node(c, b).changes == 41 and [x.part for x in c.net.values()].count("primary") == 1
    assert (p["backup_every_hours"], old["backup_every_hours"]) == (6, None)
    c.m.tend_groups()
    assert servers(c, "pool5432") == {b} and servers(c, "pool5433") == {c.a, d}
    assert ("database.update", "promote") in [(t, e.get("change")) for t, e in c.events]
    assert old["host"] == "10.0.0.50"
    # and back
    assert promote(c, c.a).status_code == 202
    rounds(c, 6)
    assert get(c, c.a)["role"] == "primary" and servers(c, "pool5432") == {c.a}


def test_nothing_is_said_to_be_lost_while_the_primary_is_changed(c):
    """The primary is stopped then, and says so. It is not dead: whoever looks now must not be asked to go on without it."""
    b = replica(c)
    rounds(c)
    assert promote(c, b).status_code == 202
    seen = []
    for _ in range(6):
        with c.m.SessionLocal() as s:
            head = s.get(c.m.Instance, c.a)
            if (head.turn or {}).get("stage") in ("freeze", "lead"):
                head.agent_error = "the database does not run"
                s.commit()
                seen.append(c.get(f"/instances/{c.a}/replicas").json()["items"][0]["may_lose"])
        rounds(c, 1)
    assert seen and set(seen) == {0} and get(c, b)["role"] == "primary"


def test_a_primary_that_does_not_stop_stays(c):
    b = replica(c)
    rounds(c)
    node(c, c.a).cannot = "a transaction holds it"
    promote(c, b)
    rounds(c)
    i = get(c, b)
    assert i["role"] == "replica" and "a transaction holds it" in i["error"] and get(c, c.a)["role"] == "primary" and node(c, c.a).running
    node(c, c.a).cannot = None
    promote(c, b)
    rounds(c, 6)
    assert get(c, b)["role"] == "primary" and get(c, b)["error"] is None


def test_a_replica_that_lacks_changes_gives_it_back(c, monkeypatch):
    b = replica(c)
    rounds(c)
    promote(c, b)
    lead = Node.lead

    def lacks(self, group):
        if self.part == "replica":
            raise program.Refused("the replica did not get the last changes of the primary")
        lead(self, group)
    monkeypatch.setattr(Node, "lead", lacks)
    rounds(c, 6)
    assert "last changes" in get(c, b)["error"] and node(c, c.a).running and node(c, c.a).part == "primary" and get(c, c.a)["health"] == "up"


def test_a_promotion_that_nobody_answers(c):
    b = replica(c)
    rounds(c)
    promote(c, b)
    c.silent.add(c.a)
    rounds(c)
    with c.m.SessionLocal() as s:
        i = s.get(c.m.Instance, c.a)
        assert i.turn["stage"] == "freeze"
        i.turn = {**i.turn, "at": (datetime.utcnow() - timedelta(minutes=5)).isoformat()}
        s.commit()
    c.m.tend_groups()
    assert "did not stop in time" in get(c, b)["error"]
    c.silent.clear()
    rounds(c)
    assert node(c, c.a).part == "primary" and node(c, c.a).running


def dies(c, iid, ago=300):
    """Its agent was heard for the last time a while ago."""
    c.silent.add(iid)
    with c.m.SessionLocal() as s:
        i = s.get(c.m.Instance, iid)
        i.agent_seen_at = datetime.utcnow() - timedelta(seconds=ago)
        i.member = {**i.member, "at": i.agent_seen_at.isoformat()}
        s.commit()


def test_the_primary_is_dead(c):
    b = replica(c)
    d = replica(c, "r2")
    rounds(c)
    node(c, c.a).changes += 5                        # nobody got these
    dies(c, c.a)
    with c.m.SessionLocal() as s:
        for iid, ago in ((b, 330), (d, 330)):
            s.get(c.m.Instance, iid).synced_at = datetime.utcnow() - timedelta(seconds=ago)
        s.commit()
    items = {x["id"]: x for x in c.get(f"/instances/{c.a}/replicas").json()["items"]}
    assert 30 <= items[b]["may_lose"] <= 45
    r = promote(c, b)
    assert r.status_code == 409 and "seconds" in r.text and "accept_loss" in r.text
    r = promote(c, b, accept_loss=True)
    assert r.status_code == 202, r.text
    assert c.servers[_srv(c, c.a)]["status"] == "SHUTOFF" and [x[3] for x in c.fake.calls if x[2].endswith("/stop")] == [{"force": True}]
    rounds(c, 5)
    assert get(c, b)["role"] == "primary" and get(c, d)["primary_id"] == b and get(c, d)["replication"] == "ok"
    old = get(c, c.a)
    assert (old["role"], old["replication"]) == ("replica", "rebuild") and not [p for g, _, p in c.rules.values() if g == _sg(c, c.a) and p.startswith("10.0.0") and "0/0" not in p]
    # if its server is started by somebody: not a second primary
    c.silent.clear()
    c.servers[_srv(c, c.a)]["status"] = "ACTIVE"
    node(c, c.a).running = True
    rounds(c)
    assert not node(c, c.a).running
    c.m.tend_groups()
    assert servers(c, "pool5432") == {b} and servers(c, "pool5433") == {d}
    assert c.post(f"/instances/{c.a}/start").status_code == 409
    # made again from the new primary
    r = c.post(f"/instances/{c.a}/rebuild", json={})
    assert r.status_code == 202, r.text
    rounds(c)
    assert get(c, c.a)["replication"] == "ok" and node(c, c.a).changes == node(c, b).changes
    c.m.tend_groups()
    assert servers(c, "pool5433") == {c.a, d}


def _srv(c, iid):
    with c.m.SessionLocal() as s:
        return s.get(c.m.Instance, iid).server_id


def test_the_node_of_the_primary_is_dead(c):
    """A stop that nobody carries out would keep the server from being brought up elsewhere."""
    b = replica(c)
    rounds(c)
    dies(c, c.a)
    host = c.servers[_srv(c, c.a)]["host"]
    c.nodes.discard(host)
    promote(c, b, accept_loss=True)
    assert "node" in get(c, b)["error"] and not [x for x in c.fake.calls if x[2].endswith("/stop")] and get(c, c.a)["role"] == "primary"
    c.fail["forced"] = (host,)                       # CloudX, or an operator, knows that it is off
    assert promote(c, b, accept_loss=True).status_code == 202
    rounds(c)
    assert get(c, b)["role"] == "primary" and get(c, b)["error"] is None


def test_another_replica_has_more(c):
    b = replica(c)
    replica(c, "r2")
    rounds(c)
    c.silent.add(b)
    node(c, c.a).changes += 5
    rounds(c)
    c.silent.discard(b)
    dies(c, c.a)
    node(c, c.a).running = False
    rounds(c)
    r = promote(c, b, accept_loss=True)
    assert r.status_code == 409 and "r2" in r.text


def test_the_last_replica_goes_and_the_address_stays(c):
    b = replica(c)
    rounds(c)
    assert c.delete(f"/instances/{b}").status_code == 202
    assert c.get(f"/instances/{b}").status_code == 404
    rounds(c)
    c.m.tend_groups()
    assert get(c, c.a)["host"] == "10.0.0.9" and servers(c, "pool5433") == {c.a} and node(c, c.a).slots == []
    assert not [p for _, _, p in c.rules.values() if p.endswith("/32")]
    assert c.delete(f"/instances/{c.a}").status_code == 202 and not c.lbs


def test_a_replica_that_is_away_gets_no_readers(c):
    b = replica(c)
    rounds(c)
    dies(c, b)
    c.m.tend_groups()
    assert servers(c, "pool5433") == {c.a} and get(c, b)["replication"] == "unknown"


def test_the_load_balancer_that_cannot_be_made_is_told(c):
    c.fail["POST lb/load-balancers"] = "413 quota of load balancers"
    b = replica(c)
    rounds(c)
    c.m.tend_groups()
    p = get(c, c.a)
    assert get(c, b)["status"] == "active" and p["host"] == "10.0.0.50" and "quota of load balancers" in p["address_error"]
    c.fail.clear()
    c.m.tend_groups()
    assert get(c, c.a)["host"] == "10.0.0.9" and get(c, c.a)["address_error"] is None


def test_a_replica_that_is_still_made_says_so(c):
    b = replica(c)
    with c.m.SessionLocal() as s:
        s.get(c.m.Instance, b).status, s.get(c.m.Instance, b).agent_hash = "building", None
        s.commit()
    r = c.post(f"/instances/{b}/promote")
    assert r.status_code == 409 and r.json()["detail"] == "Instance is building"


def its_name(c):
    return f"db-{c.a[:8]}"


def test_a_load_balancer_that_is_not_there_yet_or_goes_is_not_taken(c):
    """The load balancer was slow, and the database had stopped waiting: what it finds by the name has no address."""
    c.lbs["old"] = {"id": "old", "name": its_name(c), "vip_address": None, "provisioning_status": "PENDING_DELETE"}
    c.lbs["new"] = {"id": "new", "name": its_name(c), "vip_address": None, "provisioning_status": "PENDING_CREATE"}
    replica(c)
    rounds(c)
    c.m.tend_groups()
    p = get(c, c.a)
    assert p["host"] == "10.0.0.50" and "is being made" in p["address_error"] and set(c.lbs) == {"old", "new"}
    c.lbs["new"].update(vip_address="10.0.0.8", provisioning_status="ACTIVE")
    c.m.tend_groups()
    assert get(c, c.a)["host"] == "10.0.0.8" and get(c, c.a)["address_error"] is None


def test_a_load_balancer_whose_making_was_not_answered_goes_with_the_instance(c):
    c.fail["POST lb/load-balancers"] = "timed out"
    b = replica(c)
    rounds(c)
    c.m.tend_groups()
    c.lbs["late"] = {"id": "late", "name": its_name(c), "vip_address": "10.0.0.8", "provisioning_status": "ACTIVE"}
    c.lbs["other"] = {"id": "other", "name": "db-another", "vip_address": "10.0.0.7", "provisioning_status": "ACTIVE"}
    for iid in (b, c.a):
        assert c.delete(f"/instances/{iid}").status_code in (200, 202, 204)
    assert set(c.lbs) == {"other"}


def test_a_load_balancer_that_is_being_made_goes_with_the_instance(c, monkeypatch):
    """The sweep has asked for it, and nothing says so yet, when the group is deleted."""
    b, call, asked, deleted, made = replica(c), c.fake.call, threading.Event(), threading.Event(), []
    rounds(c)
    with c.m.SessionLocal() as s:
        s.get(c.m.Instance, c.a).balancer = None
        s.commit()
    c.lbs.clear()

    def slow(svc, method, path, *more, **kw):
        if (svc, method, path) == ("lb", "POST", "/load-balancers") and not made:
            made.append(1)
            asked.set()
            deleted.wait(.5)   # nobody deletes the row in the meantime
        return call(svc, method, path, *more, **kw)
    monkeypatch.setattr(c.fake, "call", slow)
    sweep = threading.Thread(target=c.m.tend_groups)
    sweep.start()
    assert asked.wait(5)
    for iid in (b, c.a):
        assert c.delete(f"/instances/{iid}").status_code == 202
    deleted.set()
    sweep.join()
    assert made and c.lbs == {}
    assert c.get("/instances").json()["items"] == []


def test_a_load_balancer_that_a_dead_controller_asked_for(c):
    b = replica(c)
    rounds(c)
    with c.m.SessionLocal() as s:
        i = s.get(c.m.Instance, c.a)
        i.balancer, i.tended_at = None, datetime.utcnow() - timedelta(minutes=3)
        s.commit()
    c.lbs.clear()
    c.lbs["late"] = {"id": "late", "name": its_name(c), "vip_address": "10.0.0.8", "provisioning_status": "ACTIVE"}
    with c.m.SessionLocal() as s:   # the replica went with that controller
        s.delete(s.get(c.m.Instance, b))
        s.commit()
    assert c.delete(f"/instances/{c.a}").status_code == 202
    assert c.lbs == {} and c.get("/instances").json()["items"] == []


def test_a_load_balancer_that_went_before_it_had_listeners(c):
    c.fail["POST lb/load-balancers/lb1/listeners"] = "503"
    replica(c)
    rounds(c)
    c.m.tend_groups()
    c.fail.clear()
    c.lbs.clear()
    c.m.tend_groups()
    c.m.tend_groups()
    assert get(c, c.a)["host"] == "10.0.0.9" and get(c, c.a)["address_error"] is None and len(c.lbs) == 1


def test_a_copy_that_fails(c):
    c.fail["POST block/volumes/vol2/backup"] = "no room"
    b = replica(c)
    i = get(c, b)
    assert i["status"] == "error" and "no room" in i["error"]
    c.fail.clear()
    assert c.post(f"/instances/{b}/rebuild", json={}).status_code == 202
    rounds(c)
    assert get(c, b)["replication"] == "ok"
    assert c.delete(f"/instances/{b}").status_code == 202


def test_a_point_in_time_goes_on_with_the_new_primary(c, monkeypatch):
    real = c.fake.call
    monkeypatch.setattr(c.fake, "call", lambda svc, method, path, *a, **k: {"id": "bucket1", "urls": {}} if svc == "object" else real(svc, method, path, *a, **k))
    b = replica(c)
    rounds(c)
    assert c.put(f"/instances/{c.a}/pitr", json={"keep_days": 5}).status_code == 200
    backup = c.post(f"/instances/{c.a}/backups", json={}).json()["id"]
    rounds(c)
    promote(c, b)
    rounds(c, 6)
    p, old = get(c, b), get(c, c.a)
    assert p["pitr"]["keep_days"] == 5 and old["pitr"] is None and p["backup_every_hours"] == 24 and old["backup_every_hours"] is None
    with c.m.SessionLocal() as s:
        assert s.get(c.m.Backup, backup).instance_id == b
        assert {x.instance_id for x in s.query(c.m.LogSeries)} == {b} and s.query(c.m.LogSeries).count() == 2
    assert node(c, b).on and not node(c, c.a).on


def test_the_image_of_the_primary_can_be_gone(c):
    """Another one with the same version of the engine takes its place, and the replicas of this one begin with it."""
    replica(c, image="db-new")
    d = replica(c, "r2")
    rounds(c)
    assert c.post(f"/instances/{d}/rebuild", json={"image": "db-new"}).status_code == 202
    rounds(c)
    images = [x[3]["image"] for x in c.fake.calls if x[1:3] == ("POST", "/servers")]
    assert images[-3:] == ["db-new", images[0], "db-new"] and images[0] != "db-new"


def test_a_replica_does_not_notice_that_the_primary_hangs(c):
    """Its connection is still there. What it has is only certain up to the last word of the primary."""
    b = replica(c)
    rounds(c)
    dies(c, c.a)
    with c.m.SessionLocal() as s:
        s.get(c.m.Instance, b).synced_at = None      # it was 300 seconds ago too
        s.commit()
    rounds(c)
    row, = c.get(f"/instances/{c.a}/replicas").json()["items"]
    assert row["lag"] == 0 and 5 <= row["may_lose"] <= 20
    node(c, b).changes -= 1       # and it is known that something is missing
    with c.m.SessionLocal() as s:
        s.get(c.m.Instance, b).synced_at = None
        s.commit()
    node(c, b).net = {}
    rounds(c)
    assert c.get(f"/instances/{c.a}/replicas").json()["items"][0]["may_lose"] is None


def test_the_primary_stops_answering_while_it_is_asked_to_stop(c):
    b = replica(c)
    rounds(c)
    c.silent.add(c.a)
    assert promote(c, b).status_code == 202      # it was heard some seconds ago
    rounds(c)
    assert get(c, b)["replication"] == "promoting"
    dies(c, c.a, ago=61)
    rounds(c)
    i = get(c, b)
    assert "does not answer" in i["error"] and i["replication"] != "promoting" and i["role"] == "replica"
    assert "accept_loss" in promote(c, b).text   # the next time it is said what that costs
