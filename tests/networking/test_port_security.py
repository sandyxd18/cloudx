"""OVN port_security: a port may send only from its own MAC and addresses (docs/superpowers/specs/2026-12-21-ovn-anti-spoofing-design.md).

`anti_spoofing` = enforce | audit | off. The OVN calls are recorded by a stand-in that keeps logical ports and port groups."""
import json

import pytest
import requests
from fastapi.testclient import TestClient

ADMIN = {"project_id": "proj-1", "role": "admin"}


@pytest.fixture(autouse=True)
def _router_metadata_mode(monkeypatch):
    monkeypatch.setenv("METADATA_MODE", "router")


class Ovn:
    """A stand-in for ovn-nbctl: logical ports (addresses, port_security) and port groups (ports, ACLs)."""

    def __init__(self):
        self.calls, self.lsps, self.pgs, self.open = [], {}, {}, []

    def __call__(self, *args, check=True):
        """One call is one transaction, whatever is between its `--`."""
        self.calls.append(args)
        before = {name for name, pg in self.pgs.items() if pg["acls"]}
        out, one = "", []
        for a in [*args, "--"]:
            if a != "--":
                one.append(a)
            elif one:
                out, one = self.do(*one), []
        self.open += [name for name in before if name in self.pgs and not self.pgs[name]["acls"]]
        return out

    def do(self, *args):
        flags = [a for a in args if a.startswith("--")]
        words = [a for a in args if not a.startswith("--")]
        cmd, rest = words[0], words[1:]
        if cmd == "lsp-add":
            self.lsps.setdefault(rest[1], {"addresses": [], "port_security": [], "uuid": f"uuid-{rest[1]}"})
        elif cmd == "lsp-del":
            self.lsps.pop(rest[0], None)
        elif cmd == "lsp-set-addresses" and rest[0] in self.lsps:
            self.lsps[rest[0]]["addresses"] = rest[1:]
        elif cmd == "lsp-set-port-security":
            self.lsps[rest[0]]["port_security"] = rest[1:]
        elif cmd == "pg-add":
            self.pgs.setdefault(rest[0], {"ports": set(), "acls": []})
        elif cmd == "pg-del":
            if "--if-exists" not in flags:   # the real pg-del has no --if-exists: it fails, and the caller does not look
                self.pgs.pop(rest[0], None)
        elif cmd == "destroy" and rest[0] == "Port_Group":   # with --if-exists a group that is not there is no error
            self.pgs.pop(rest[1], None)
        elif cmd == "acl-del":
            self.pgs[rest[0]]["acls"] = []
        elif cmd == "acl-add":
            self.pgs[rest[0]]["acls"].append({"flags": flags, "direction": rest[1], "priority": rest[2], "match": rest[3], "action": rest[4]})
        elif cmd == "add" and rest[0] == "port_group":
            self.pgs[rest[1]]["ports"].add(rest[3])
        elif cmd == "remove" and rest[0] == "port_group":
            self.pgs[rest[1]]["ports"].discard(rest[3])
        elif cmd == "find" and rest[0] == "port_group" and "--format=json" in flags:
            return json.dumps({"headings": ["name"], "data": [[name] for name in self.pgs]})
        elif cmd == "find" and rest[0] == "port_group" and rest[1].startswith("ports{>=}"):
            return "\n\n".join(name for name, pg in self.pgs.items() if rest[1].partition("}")[2] in pg["ports"])
        elif cmd == "find" and rest[0] == "port_group":
            name = rest[1].partition("=")[2]
            return name if name in self.pgs else ""
        elif cmd == "find" and rest[0] == "Logical_Switch_Port" and "--format=json" in flags:
            def cell(entries):
                return ["set", list(entries)] if len(entries) != 1 else entries[0]
            return json.dumps({"headings": ["name", "port_security"], "data": [[n, cell(v["port_security"])] for n, v in self.lsps.items()]})
        elif cmd == "find" and rest[0] == "Logical_Switch_Port":
            name = rest[1].partition("=")[2]
            return f"_uuid : {self.lsps[name]['uuid']}" if name in self.lsps else ""
        return "uuid-1" if "create" in args else ""

    def port_security_calls(self):
        return [c for c in self.calls if "lsp-set-port-security" in c]

    def spoof_groups(self):
        return {name: pg for name, pg in self.pgs.items() if name.startswith("pg_spoof_")}


@pytest.fixture
def api(networking, monkeypatch):
    from shared.auth_middleware import require_auth, require_user_or_internal

    who = dict(ADMIN)
    networking.app.dependency_overrides[require_auth] = lambda: who
    networking.app.dependency_overrides[require_user_or_internal] = lambda: who
    ovn = Ovn()

    def no_auth_api(url, **kwargs):
        raise requests.ConnectionError("auth-api is not part of this test")

    monkeypatch.setattr(requests, "get", no_auth_api)
    monkeypatch.setattr(networking.ovn_cli, "ovn", ovn)
    monkeypatch.setattr(networking.events, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    networking.ovn, networking.who = ovn, who
    networking.client = TestClient(networking.app, raise_server_exceptions=False)
    assert networking.client.post("/networks", json={"name": "net-a"}).status_code == 201
    r = networking.client.post("/subnets", json={"name": "s1", "network": "net-a", "cidr": "10.1.0.0/24", "gateway": "10.1.0.1"})
    assert r.status_code == 201, r.text
    with networking.SessionLocal() as db:
        db.add(networking.SecurityGroup(name="default", project_id=None))
        db.commit()
    return networking


def mode(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("ANTI_SPOOFING", raising=False)
    else:
        monkeypatch.setenv("ANTI_SPOOFING", value)


def make(api, name="p1", **extra):
    r = api.client.post("/ports", json={"name": name, "network": "net-a", **extra})
    assert r.status_code == 201, r.text
    body = r.json()
    return body, f"port-{body['id']}"


# ── enforce ───────────────────────────────────────────────────────────────────

def test_enforce_gives_ovn_the_addresses_of_the_port_as_its_port_security(api, monkeypatch):
    mode(monkeypatch, "enforce")

    port, lsp = make(api)

    entry = f"{port['mac_address']} {port['fixed_ip']}"
    assert api.ovn.lsps[lsp]["addresses"] == [entry]
    assert api.ovn.lsps[lsp]["port_security"] == [entry]
    assert api.ovn.spoof_groups() == {}


def test_enforce_follows_the_allowed_address_pairs(api, monkeypatch):
    mode(monkeypatch, "enforce")
    port, lsp = make(api)

    r = api.client.patch(f"/ports/{port['id']}", json={"allowed_address_pairs": [
        {"ip_address": "10.1.0.50"}, {"ip_address": "10.1.0.60", "mac_address": "fa:16:3e:aa:bb:cc"}]})
    assert r.status_code == 200, r.text

    ps = api.ovn.lsps[lsp]["port_security"]
    assert ps == api.ovn.lsps[lsp]["addresses"]
    assert ps == [f"{port['mac_address']} {port['fixed_ip']} 10.1.0.50", "fa:16:3e:aa:bb:cc 10.1.0.60"]
    api.client.patch(f"/ports/{port['id']}", json={"allowed_address_pairs": []})
    assert api.ovn.lsps[lsp]["port_security"] == [f"{port['mac_address']} {port['fixed_ip']}"]


def test_a_port_with_port_security_off_is_left_unrestricted(api, monkeypatch):
    mode(monkeypatch, "enforce")

    port, lsp = make(api, port_security_enabled=False)

    assert api.ovn.lsps[lsp]["addresses"]
    assert api.ovn.lsps[lsp]["port_security"] == []


def test_turning_port_security_off_and_on_moves_the_restriction(api, monkeypatch):
    mode(monkeypatch, "enforce")
    port, lsp = make(api)
    entry = f"{port['mac_address']} {port['fixed_ip']}"

    assert api.client.post(f"/ports/{port['id']}/security/disable").status_code == 200
    assert api.ovn.lsps[lsp]["port_security"] == []
    assert api.client.post(f"/ports/{port['id']}/security/enable").status_code == 200
    assert api.ovn.lsps[lsp]["port_security"] == [entry]


def test_ports_owned_by_the_network_are_not_restricted(api, monkeypatch):
    mode(monkeypatch, "enforce")

    _, lsp = make(api, name="dhcp-like", device_owner="network:dhcp")

    assert api.ovn.port_security_calls() == []


# ── off, default and bad values ───────────────────────────────────────────────

def test_off_never_touches_port_security_or_port_groups(api, monkeypatch):
    mode(monkeypatch, "off")
    port, lsp = make(api)
    api.client.patch(f"/ports/{port['id']}", json={"allowed_address_pairs": [{"ip_address": "10.1.0.50"}]})
    api.client.post(f"/ports/{port['id']}/security/disable")

    assert api.ovn.port_security_calls() == []
    assert api.ovn.spoof_groups() == {}


@pytest.mark.parametrize("value, expected", [(None, "audit"), ("", "audit"), ("ENFORCE", "enforce"), (" off ", "off"), ("sure", "audit")])
def test_the_setting_defaults_to_audit_and_a_bad_value_counts_as_the_default(api, monkeypatch, value, expected):
    mode(monkeypatch, value)

    assert api.config.anti_spoofing() == expected


# ── audit ─────────────────────────────────────────────────────────────────────

def group_of(api, port):
    return f"pg_spoof_{port['id'].replace('-', '')}"


def test_audit_restricts_nothing_but_logs_what_enforce_would_drop(api, monkeypatch):
    mode(monkeypatch, "audit")

    port, lsp = make(api)

    assert api.ovn.lsps[lsp]["port_security"] == []
    pg = api.ovn.spoof_groups()[group_of(api, port)]
    assert pg["ports"] == {f"uuid-{lsp}"}
    (acl,) = pg["acls"]
    assert acl["direction"] == "from-lport" and acl["action"] == "allow"
    assert "--log" in acl["flags"] and "--severity=info" in acl["flags"] and f"--name=spoof_{port['id']}" in acl["flags"]
    assert acl["match"].startswith(f"inport == @{group_of(api, port)} && !(")
    assert port["mac_address"] in acl["match"] and port["fixed_ip"] in acl["match"]


def test_audit_match_follows_the_pairs(api, monkeypatch):
    mode(monkeypatch, "audit")
    port, _ = make(api)

    api.client.patch(f"/ports/{port['id']}", json={"allowed_address_pairs": [{"ip_address": "10.1.0.50"}]})

    (acl,) = api.ovn.spoof_groups()[group_of(api, port)]["acls"]
    assert "10.1.0.50" in acl["match"]


def test_audit_is_off_for_a_port_with_port_security_off_and_for_a_deleted_port(api, monkeypatch):
    mode(monkeypatch, "audit")
    port, _ = make(api)
    other, _ = make(api, "p2")
    assert len(api.ovn.spoof_groups()) == 2

    api.client.post(f"/ports/{port['id']}/security/disable")
    assert list(api.ovn.spoof_groups()) == [group_of(api, other)]
    api.client.post(f"/ports/{port['id']}/security/enable")
    assert group_of(api, port) in api.ovn.spoof_groups()
    assert api.client.delete(f"/ports/{other['id']}").status_code == 200
    assert list(api.ovn.spoof_groups()) == [group_of(api, port)]


# ── the match of the audit ACL ────────────────────────────────────────────────

def test_audit_match_for_an_ipv4_port(api):
    from services.networking.app import port_security

    match = port_security.audit_match("pg_x", ["fa:16:3e:00:00:01 10.1.0.5"])

    assert match == ("inport == @pg_x && !((eth.src == fa:16:3e:00:00:01 && (!ip4 || ip4.src == {10.1.0.5, 0.0.0.0})"
                     " && (!ip6 || ip6.src == {fe80::/64, ::}) && (!arp || arp.spa == {10.1.0.5, 0.0.0.0})))")


def test_audit_match_for_an_ipv6_only_port_a_mac_only_port_and_several_entries(api):
    from services.networking.app import port_security

    v6 = port_security.audit_match("pg_x", ["fa:16:3e:00:00:01 fd00::5"])
    assert "(!ip4 || ip4.src == {0.0.0.0})" in v6 and "ip6.src == {fd00::5, fe80::/64, ::}" in v6 and "(!arp || arp.spa == {0.0.0.0})" in v6
    bare = port_security.audit_match("pg_x", ["fa:16:3e:00:00:01"])
    assert bare == "inport == @pg_x && !((eth.src == fa:16:3e:00:00:01))"
    two = port_security.audit_match("pg_x", ["fa:16:3e:00:00:01 10.1.0.5", "fa:16:3e:aa:bb:cc 10.1.0.9"])
    assert two.count("eth.src ==") == 2 and ") || (" in two


# ── reconcile ─────────────────────────────────────────────────────────────────

def reconcile(api):
    from services.networking.app import port_security
    with api.SessionLocal() as db:
        port_security.reconcile(db)


def test_reconcile_brings_every_port_to_the_mode_and_then_changes_nothing(api, monkeypatch):
    mode(monkeypatch, "off")
    a, lsp_a = make(api, "a")
    b, lsp_b = make(api, "b", port_security_enabled=False)
    assert api.ovn.port_security_calls() == []

    mode(monkeypatch, "enforce")
    reconcile(api)
    assert api.ovn.lsps[lsp_a]["port_security"] == [f"{a['mac_address']} {a['fixed_ip']}"]
    assert api.ovn.lsps[lsp_b]["port_security"] == []
    api.ovn.calls.clear()
    reconcile(api)
    assert api.ovn.port_security_calls() == [] and [c for c in api.ovn.calls if "lsp-set-port-security" in c or "acl-add" in c] == []

    mode(monkeypatch, "audit")
    reconcile(api)
    assert api.ovn.lsps[lsp_a]["port_security"] == []
    assert list(api.ovn.spoof_groups()) == [group_of(api, a)]

    mode(monkeypatch, "off")
    reconcile(api)
    assert api.ovn.lsps[lsp_a]["port_security"] == [] and api.ovn.spoof_groups() == {}


def test_reconcile_fixes_a_port_that_drifted_and_leaves_ports_of_the_network_alone(api, monkeypatch):
    mode(monkeypatch, "enforce")
    a, lsp_a = make(api, "a")
    owned, lsp_o = make(api, "o", device_owner="network:dhcp")
    api.ovn.lsps[lsp_a]["port_security"] = ["fa:16:3e:de:ad:00 1.2.3.4"]
    api.ovn.lsps[lsp_o]["port_security"] = ["x"]
    api.ovn.calls.clear()

    reconcile(api)

    assert api.ovn.lsps[lsp_a]["port_security"] == [f"{a['mac_address']} {a['fixed_ip']}"]
    assert api.ovn.lsps[lsp_o]["port_security"] == ["x"]


def test_reconcile_removes_the_audit_group_of_a_port_that_is_gone(api, monkeypatch):
    mode(monkeypatch, "audit")
    a, _ = make(api, "a")
    api.ovn.pgs["pg_spoof_deadbeef"] = {"ports": set(), "acls": []}
    api.ovn.pgs["pg_" + "1" * 32] = {"ports": set(), "acls": []}   # a security group's, not ours

    reconcile(api)

    assert list(api.ovn.spoof_groups()) == [group_of(api, a)]
    assert "pg_" + "1" * 32 in api.ovn.pgs


def test_the_port_pass_survives_its_failure_and_runs_the_reconcile(api, monkeypatch):
    from services.networking.app import port_security, reconciler

    seen = []
    monkeypatch.setattr(port_security, "reconcile", lambda db: seen.append(type(db).__name__))
    reconciler.reconcile_ports()
    assert seen == ["Session"]

    def broken(db):
        raise RuntimeError("OVN is away")

    monkeypatch.setattr(port_security, "reconcile", broken)
    reconciler.reconcile_ports()   # logged, never raised: the next pass goes on


def test_on_postgresql_only_the_worker_that_gets_the_lock_runs_the_pass(api, monkeypatch):
    from services.networking.app import db as dbmod, port_security, reconciler

    class Scalar:
        def __init__(self, value):
            self.value = value

        def scalar(self):
            return self.value

    class Session:
        def __init__(self, lock):
            self.lock, self.statements, self.rolled_back = lock, [], False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get_bind(self):
            return type("Bind", (), {"dialect": type("Dialect", (), {"name": "postgresql"})()})()

        def execute(self, statement):
            self.statements.append(str(statement))
            return Scalar(self.lock)

        def rollback(self):
            self.rolled_back = True

    ran = []
    monkeypatch.setattr(port_security, "reconcile", lambda db: ran.append(db))
    for lock, runs in ((False, 0), (True, 1)):
        ran.clear()
        session = Session(lock)
        monkeypatch.setattr(dbmod, "SessionLocal", lambda session=session: session)
        reconciler.reconcile_ports()
        assert len(ran) == runs and "pg_try_advisory_xact_lock" in session.statements[0]
        assert session.rolled_back is bool(runs)   # the lock is released by ending the transaction


def test_the_service_starts_the_port_pass(api, monkeypatch):
    from services.networking.app import reconciler

    started = []
    monkeypatch.setattr(reconciler.threading, "Thread", lambda target, daemon: type("T", (), {"start": lambda self: started.append(target.__name__)})())

    reconciler.start_port_security_thread()

    assert started == ["port_security_loop"]
    assert api.main.reconciler is reconciler
