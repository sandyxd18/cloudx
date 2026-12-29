"""load-balancer-api with the real networking-api next to it (tests/networking_peer.py) and an OVN that remembers what it was told."""
import json
import re
import shlex
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from tests.key_manager_peer import KeyManager
from tests.networking_peer import OTHER, networking_peer
from tests.stack import fresh_service

P1 = {"sub": "u1", "username": "u1", "project_id": "p1", "role": "member", "roles": ["member"], "scope_type": "project"}


class FakeOvn:
    """The part of ovn-nbctl and ovn-sbctl that the driver uses: list, create, set, add, remove and destroy, all of a call or nothing."""

    def __init__(self):
        self.tables = {t: {} for t in ("load_balancer", "load_balancer_health_check", "logical_switch", "logical_switch_port", "logical_router", "logical_router_port")}
        self.monitors: list[dict] = []   # rows of service_monitor
        self.calls: list[list[str]] = []  # those that change something
        self.down = False
        self.count = 0

    def new(self, table, **columns):
        self.count += 1
        uuid = f"00000000-0000-0000-0000-{self.count:012d}"
        empty = {"load_balancer": {"protocol": None, "vips": {}, "options": {}, "selection_fields": [], "ip_port_mappings": {}, "external_ids": {}, "health_check": []},
                 "load_balancer_health_check": {"options": {}}, "logical_switch": {"ports": [], "load_balancer": []},
                 "logical_switch_port": {"type": "", "options": {}}, "logical_router": {"ports": [], "load_balancer": [], "external_ids": {}},
                 "logical_router_port": {"networks": [], "gateway_chassis": [], "ha_chassis_group": []}}[table]
        self.tables[table][uuid] = {"_uuid": uuid, **json.loads(json.dumps(empty)), **columns}
        return uuid

    def named(self, table, name):
        return next((r for r in self.tables[table].values() if r["name"] == name), None)

    def switch(self, name, *ports):
        return self.new("logical_switch", name=name, ports=list(ports))

    # ── the command line ──
    @staticmethod
    def _parse(text):
        if text[:1] == "{":
            return dict(re.findall(r'"([^"]*)"="([^"]*)"', text))
        if text[:1] == "[":
            return [x for x in text[1:-1].split(",") if x]
        return text.strip('"')

    @staticmethod
    def _cell(value, column):
        if isinstance(value, dict):
            return ["map", [list(x) for x in value.items()]]
        if value is None:
            return ["set", []]
        if isinstance(value, list):
            cells = [["uuid", v] if column in ("ports", "load_balancer", "health_check") else v for v in value]
            return cells[0] if len(cells) == 1 else ["set", cells]
        return ["uuid", value] if column == "_uuid" else value

    def _list(self, args):
        columns = next(a for a in args if a.startswith("--columns=")).removeprefix("--columns=").split(",")
        table = args[-1]
        rows = self.monitors if table == "service_monitor" else self.tables[table].values()
        return json.dumps({"headings": columns, "data": [[self._cell(r[c], c) for c in columns] for r in rows]})

    def _change(self, args):
        steps, step = [], []
        for a in [*args, "--"]:
            if a != "--":
                step.append(a)
            elif step:
                steps.append(step)
                step = []
        names = {}
        for s in steps:   # rows of this call may be named before they are made
            if s[0].startswith("--id="):
                names[s[0].removeprefix("--id=")] = self.new(s[2])
        ref = lambda x: names.get(x, x)   # noqa: E731
        for s in steps:
            flags, (verb, table, *rest) = [a for a in s if a.startswith("--")], [a for a in s if not a.startswith("--")]
            rows = self.tables[table]
            if verb in ("create", "set"):
                uuid, columns = (names[flags[0].removeprefix("--id=")], rest) if verb == "create" else (ref(rest[0]), rest[1:])
                for c in columns:
                    key, value = c.split("=", 1)
                    value = self._parse(value)
                    rows[uuid][key] = [ref(v) for v in value] if isinstance(value, list) else value
            elif verb in ("add", "remove"):
                uuid, column, value = rest[0], rest[1], ref(rest[2])
                assert (value in rows[uuid][column]) == (verb == "remove"), s
                rows[uuid][column].append(value) if verb == "add" else rows[uuid][column].remove(value)
            elif verb == "destroy":
                assert rest[0] in rows or "--if-exists" in flags, s
                rows.pop(rest[0], None)
                for other in (*self.tables["logical_switch"].values(), *self.tables["logical_router"].values()):
                    if rest[0] in other["load_balancer"]:
                        other["load_balancer"].remove(rest[0])
            else:
                raise AssertionError(f"unknown to the fake OVN: {shlex.join(s)}")
        used = {c for lb in self.tables["load_balancer"].values() for c in lb["health_check"]}
        for uuid in set(self.tables["load_balancer_health_check"]) - used:   # not a root table
            del self.tables["load_balancer_health_check"][uuid]

    def run(self, cmd, **kw):
        if self.down:
            return SimpleNamespace(returncode=1, stdout="", stderr="connection refused")
        args = [a for a in cmd[1:] if not a.startswith(("--db=", "--timeout="))]
        if "list" in args:
            return SimpleNamespace(returncode=0, stdout=self._list(args), stderr="")
        self.calls.append(args)
        self._change(args)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    # ── what a test wants to know ──
    def lb(self, listener_id):
        return self.named("load_balancer", f"cloudx-ls-{listener_id}")

    def checks(self, listener_id):
        rows = self.tables["load_balancer_health_check"]
        return {rows[u]["vip"]: rows[u]["options"] for u in self.lb(listener_id)["health_check"]}

    def on(self, listener_id):
        """The names of the switches that have the load balancer of a listener, and how many routers do."""
        uuid = self.lb(listener_id)["_uuid"]
        return {s["name"] for s in self.tables["logical_switch"].values() if uuid in s["load_balancer"]}, \
            sum(uuid in r["load_balancer"] for r in self.tables["logical_router"].values())


@pytest.fixture
def lbs(monkeypatch, tmp_path):
    """The service, as project p2 (network net-p2) unless `as_` says otherwise."""
    monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")
    monkeypatch.setenv("CORS_ORIGINS", "*")
    net, seen = networking_peer(monkeypatch, tmp_path)
    km = KeyManager(monkeypatch, tmp_path)
    m = fresh_service("load_balancer", monkeypatch, tmp_path)
    ovn, events, who, limits, legs, chassis = FakeOvn(), [], dict(OTHER), {}, [], []
    monkeypatch.setattr(m.ovn_l4, "run", ovn.run)
    monkeypatch.setattr(m.peers, "publish_event", lambda kind, payload: events.append((kind, payload)))
    monkeypatch.setattr(m.quota, "limits_of", lambda project: limits)
    monkeypatch.setattr(m.peers, "compute_hosts", lambda: ["node1", "node2"])
    names = {}
    monkeypatch.setattr(m.dns_names, "register", lambda owner, project, fqdn, kind, records, scope="public": names.update({owner: (fqdn, records)}))
    monkeypatch.setattr(m.dns_names, "unregister", lambda owner: names.pop(owner, None))

    def net_ovn(*args, **kw):   # what networking tells OVN about ports, as far as the driver reads it
        text = " ".join(map(str, args))
        if "options:requested-chassis" in text:
            chassis.append(text.split('"')[1])
        if "lsp-set-type" in args:
            legs.append(text)
            name = args[args.index("lsp-set-type") + 1]
            if not ovn.named("logical_switch_port", name):
                home["ports"].append(ovn.new("logical_switch_port", name=name))
            ovn.named("logical_switch_port", name)["type"] = "router"
        return ""
    monkeypatch.setattr(net.ovn_cli, "ovn", net_ovn)
    from shared.auth_middleware import require_auth
    m.app.dependency_overrides[require_auth] = lambda: dict(who)
    client = TestClient(m.app, raise_server_exceptions=False)

    def as_(identity):
        who.clear()
        who.update(identity)

    def nlb(name="web", **kw):
        r = client.post("/load-balancers", json={"name": name, "lb_type": "NLB", "vip_network_id": "net-p2", **kw})
        assert r.status_code == 201, r.text
        return r.json()

    def alb(name="web", host="node1", **kw):
        alive(host)
        r = client.post("/load-balancers", json={"name": name, "lb_type": "ALB", "vip_network_id": "net-p2", **kw})
        assert r.status_code == 201, r.text
        return r.json()

    def alive(*hosts, at=None):
        with m.SessionLocal() as db:
            for h in hosts:
                db.merge(m.LBAgentHost(host=h, last_seen=at or datetime.utcnow()))
            db.commit()

    def ok(method, path, status=200, **body):
        r = client.request(method, path, **({"json": body} if method not in ("GET", "DELETE") else {}))
        assert r.status_code == status, r.text
        return r.json() if r.content else None

    def agent(host, method="GET", what="", **kw):
        r = client.request(method, f"/internal/lb-agent/{host}{what}", headers={"X-Internal-Token": "s3cret"}, **kw)
        assert r.status_code == 200, r.text
        return r.json()

    def works(host="node1"):
        """lb-worker on `host` does all that it is told."""
        state = agent(host, what="?reports=true&certificates=fetch")
        agent(host, "POST", "/report", json={"applied": {x["lb"]["id"]: {"revision": x["lb"]["revision"]} for x in state["load_balancers"]},
                                             "running": [x["lb"]["id"] for x in state["load_balancers"]]})
        return state["load_balancers"]

    ovn.switch("p2-net")   # the switch of a network made before 1.0.20 is named as the network
    home = ovn.named("logical_switch", "p2-net")
    n = net.models
    with net.db.SessionLocal() as db:   # a router to the external network, for floating IPs
        db.add(n.Router(id="r", name="r", project_id="p2", external_network_id="net-ext"))
        db.flush()
        for i, subnet in enumerate(("sub-net-p1", "sub-net-p2")):
            db.add(n.RouterInterface(router_id="r", subnet_id=subnet, router_port_name=f"rp{i}", switch_port_name=f"sp{i}", mac_address=f"02:00:00:00:01:0{i}", ip_address="x"))
        db.commit()
    return SimpleNamespace(m=m, net=net, km=km, seen=seen, ovn=ovn, events=events, client=client, as_=as_, limits=limits, names=names, legs=legs,
                           nlb=nlb, alb=alb, chassis=chassis, alive=alive, ok=ok, agent=agent, works=works)


@pytest.fixture
def plain(monkeypatch, tmp_path):
    """The service with nothing around it: changes are stored, and that is all."""
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    m = fresh_service("load_balancer", monkeypatch, tmp_path)
    monkeypatch.setattr(m.apply, "one", lambda *a, **kw: True)
    monkeypatch.setattr(m.peers, "publish_event", lambda *a: None)
    return m
