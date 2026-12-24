"""What a load balancer accepts, serves and measures: certificates, client certificates, members of a server group, health checks."""
import datetime as dt
import importlib
import json

import pytest
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi import HTTPException
from shared.haproxy_cfg import render

P1 = {"sub": "u1", "project_id": "p1", "role": "member"}


@pytest.fixture
def m(monkeypatch, tmp_path):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/lb.db")
    import services.load_balancer.app.main as m
    importlib.reload(m)
    m.Base.metadata.create_all(m.engine)
    monkeypatch.setattr(m, "_reapply", lambda db, lb: None)
    monkeypatch.setattr(m, "_apply_lb_state", lambda db, lb: None)
    with m.SessionLocal() as db:
        for p in ("p1", "p2"):
            db.add(m.LoadBalancer(id=f"lb-{p}", name=p, project_id=p, lb_type="ALB", vip_address="10.0.0.5", vip_port_id=f"vip-{p}",
                                  vip_network_id=f"net-{p}", host="n1", provisioning_status="ACTIVE"))
            db.add(m.LBCertificate(id=f"cert-{p}", load_balancer_id=f"lb-{p}", name="c", certificate_pem="CERT", private_key_pem="KEY"))
        db.add(m.Listener(id="ls-p1", load_balancer_id="lb-p1", name="l", protocol="HTTP", protocol_port=80, default_pool_id="pool-p1"))
        db.add(m.Pool(id="pool-p1", load_balancer_id="lb-p1", listener_id="ls-p1", name="p", protocol="HTTP", lb_algorithm="ROUND_ROBIN", server_group_id="g1"))
        db.commit()
    return m


def _status(call) -> int:
    with pytest.raises(HTTPException) as e:
        call()
    return e.value.status_code


# ── Certificates of a listener ────────────────────────────────────────────────

def _https(m, **kw):
    return m.ListenerIn(**{"name": "s", "protocol": "HTTPS", "protocol_port": 443, "certificate_id": "cert-p1", **kw})


def test_a_listener_takes_only_a_certificate_of_its_own_load_balancer(m):
    with m.SessionLocal() as db:
        assert _status(lambda: m.create_listener("lb-p1", _https(m, certificate_id="cert-p2"), P1, db)) == 404
        assert _status(lambda: m.create_listener("lb-p1", _https(m, certificate_id="nope"), P1, db)) == 404
        assert db.query(m.Listener).filter_by(protocol="HTTPS").count() == 0
        assert m.create_listener("lb-p1", _https(m), P1, db)["ssl_cert_path"]


def test_an_https_listener_of_an_alb_needs_a_certificate_and_of_an_nlb_does_not(m):
    with m.SessionLocal() as db:
        assert _status(lambda: m.create_listener("lb-p1", _https(m, certificate_id=None), P1, db)) == 400
        db.get(m.LoadBalancer, "lb-p1").lb_type = "NLB"
        db.commit()
        assert m.create_listener("lb-p1", _https(m, certificate_id=None), P1, db)["protocol"] == "HTTPS"   # passed on as TCP


def test_a_stored_listener_with_a_foreign_certificate_is_not_served(m):
    """Neither with the other project's key nor without TLS."""
    with m.SessionLocal() as db:
        db.add(m.Listener(id="old", load_balancer_id="lb-p1", name="o", protocol="HTTPS", protocol_port=443, certificate_id="cert-p2"))
        db.commit()
        state = m.lb_state(db, db.get(m.LoadBalancer, "lb-p1"), with_pem=True)
        assert [ls["id"] for ls in state] == ["ls-p1"]
        assert m._listener_to_dict(db.get(m.Listener, "old"), db, with_pem=True)["ssl_cert_path"] is None


def test_a_foreign_listener_does_not_keep_a_certificate_from_being_deleted(m):
    with m.SessionLocal() as db:
        db.add(m.Listener(id="old", load_balancer_id="lb-p1", name="o", protocol="HTTPS", protocol_port=443, certificate_id="cert-p2"))
        db.commit()
        m.delete_certificate("lb-p2", "cert-p2", {**P1, "project_id": "p2"}, db)
        assert db.get(m.LBCertificate, "cert-p2") is None


def test_start_names_the_listeners_that_need_a_look(m, caplog):
    with m.SessionLocal() as db:
        db.add(m.Listener(id="foreign", load_balancer_id="lb-p1", name="o", protocol="HTTPS", protocol_port=443, certificate_id="cert-p2"))
        db.add(m.Listener(id="plain", load_balancer_id="lb-p1", name="o", protocol="HTTPS", protocol_port=444))
        db.add(m.Listener(id="fine", load_balancer_id="lb-p1", name="o", protocol="HTTPS", protocol_port=445, certificate_id="cert-p1"))
        db.commit()
    m._warn_about_listeners()
    assert "foreign" in caplog.text and "plain" in caplog.text and "fine" not in caplog.text and "ls-p1" not in caplog.text


# ── Names in client certificates ──────────────────────────────────────────────

def _render(rule):
    return render({"vip_address": "10.0.0.5"}, [{
        "id": "l1", "protocol": "HTTPS", "protocol_port": 443, "ssl_cert_path": "/c.pem", "client_ca_path": "/ca.pem",
        "client_authentication": "OPTIONAL", "default_pool_id": None, "pools": [],
        "policies": [{"action": "REJECT", "position": 1, "rules": [{"type": "SSL_DN_FIELD", "compare_type": "EQUAL_TO", "value": "alice", "key": "CN", **rule}]}]}])


@pytest.mark.parametrize("invert, cond", [(False, "if p0r0 "), (True, "if !p0r0 ")])
def test_a_name_counts_only_when_the_certificate_was_verified(invert, cond):
    lines = [ln.strip() for ln in _render({"invert": invert}).splitlines()]
    var = lines.index("http-request set-var(txn.p0r0) ssl_c_s_dn(CN) if { ssl_c_used } { ssl_c_verify 0 }")
    acl = lines.index("acl p0r0 var(txn.p0r0) -m str alice")
    deny = next(i for i, ln in enumerate(lines) if ln.startswith("http-request deny"))
    assert var < deny and acl < deny and cond in lines[deny]
    assert not any(ln.startswith("acl") and "ssl_c_s_dn" in ln for ln in lines)


# ── lb-worker: what makes haproxy load its files again ────────────────────────

def _pki():
    key, name, t = ec.generate_private_key(ec.SECP256R1()), x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ca")]), dt.datetime.now(dt.timezone.utc)
    ca = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(t).not_valid_after(t + dt.timedelta(days=9)).sign(key, hashes.SHA256()))
    return ca.public_bytes(serialization.Encoding.PEM).decode()


@pytest.mark.parametrize("field", ["ssl_pem", "client_ca_pem", "client_crl_pem"])
def test_a_new_certificate_ca_or_crl_reloads_haproxy_once(monkeypatch, tmp_path, field):
    import services.lb_worker.app.main as w
    ran = []
    monkeypatch.setattr(w, "ROOT", tmp_path / "lb")
    monkeypatch.setattr(w, "_applied", {})
    monkeypatch.setattr(w, "ensure_netns", lambda lb: None)
    monkeypatch.setattr(w, "sh", lambda *c, ok=False: ran.append(c) or "")
    monkeypatch.setattr(w, "pid_of", lambda d: 42 if ran else None)
    ls = {"id": "l1", "protocol": "HTTPS", "protocol_port": 443, "pools": [], "policies": [], "default_pool_id": None,
          "client_authentication": "MANDATORY", "ssl_pem": "one", "client_ca_pem": _pki(), "client_crl_pem": "one",
          **{f: str(tmp_path / f) for f in ("ssl_cert_path", "client_ca_path", "client_crl_path")}}
    starts = lambda: [c for c in ran if "-D" in c]   # noqa: E731
    lb = {"id": "lb1", "vip_address": "10.0.0.5"}
    w.apply_lb(lb, [ls])
    w.apply_lb(lb, [ls])
    assert len(starts()) == 1
    ls = {**ls, field: _pki()}
    w.apply_lb(lb, [ls])
    w.apply_lb(lb, [ls])
    assert len(starts()) == 2 and "-sf" in starts()[1]


# ── Members of a server group ─────────────────────────────────────────────────

class _Servers:
    def __init__(self, items):
        self.items = items

    def raise_for_status(self):
        pass

    def json(self):
        return {"items": self.items}


@pytest.fixture
def group(m, monkeypatch):
    """Sets what compute-api answers; None: it is down."""
    def answer(items):
        def get(*a, **k):
            if items is None:
                raise requests.ConnectionError("down")
            return _Servers(items)
        monkeypatch.setattr(m.requests, "get", get)
    monkeypatch.setattr(m.catalog, "url", lambda s: "http://compute")
    with m.SessionLocal() as db:
        db.add(m.Member(id="m1", pool_id="pool-p1", address="10.0.0.10", protocol_port=8080, weight=5, instance_id="i1", operating_status="OFFLINE"))
        db.add(m.Member(id="m2", pool_id="pool-p1", address="10.0.0.11", protocol_port=8080, instance_id="gone"))
        db.add(m.Member(id="m3", pool_id="pool-p1", address="10.0.0.12", protocol_port=9090))
        db.commit()
    return answer


def _srv(i, ip, project="p1"):
    return {"id": i, "fixed_ip": ip, "project_id": project}


def _members(m, db):
    return {x.id if x.id in ("m1", "m2", "m3") else x.instance_id: (x.address, x.protocol_port, x.weight, x.instance_id) for x in db.query(m.Member)}


def test_a_sync_changes_nothing_when_compute_does_not_answer(m, group):
    group(None)
    with m.SessionLocal() as db:
        before = _members(m, db)
        assert _status(lambda: m.sync_pool_members("pool-p1", P1, db)) == 503
        db.rollback()
        assert _members(m, db) == before


def test_a_sync_keeps_ports_weights_and_ids_and_adds_and_removes(m, group):
    group([_srv("i1", "10.0.0.20"), _srv("i3", "10.0.0.12"), _srv("i4", "10.0.0.13"), _srv("i5", "10.0.0.14", "p2")])
    with m.SessionLocal() as db:
        out = m.sync_pool_members("pool-p1", P1, db)["members"]
        assert _members(m, db) == {"m1": ("10.0.0.20", 8080, 5, "i1"),   # its address changed
                                   "m3": ("10.0.0.12", 9090, 1, "i3"),   # added by address, known now
                                   "i4": ("10.0.0.13", 8080, 1, "i4")}   # new: the port that most members use
        assert db.get(m.Member, "m1").operating_status == "OFFLINE"
        assert len(out) == 3 and all(x["id"] for x in out)


def test_a_sync_by_an_administrator_takes_the_servers_of_the_load_balancers_project(m, group):
    group([_srv("i1", "10.0.0.10"), _srv("a1", "10.0.0.66", "adm")])
    with m.SessionLocal() as db:
        m.sync_pool_members("pool-p1", {"sub": "a", "project_id": "adm", "role": "admin"}, db)
        assert list(_members(m, db)) == ["m1"]


def test_an_empty_group_empties_the_pool(m, group):
    group([])
    with m.SessionLocal() as db:
        assert m.sync_pool_members("pool-p1", P1, db)["members"] == [] and not _members(m, db)


def test_a_pool_of_a_group_is_not_made_without_its_members(m, group):
    group(None)
    new = m.PoolIn(name="q", server_group_id="g1", protocol_port=8080)
    with m.SessionLocal() as db:
        assert _status(lambda: m.create_pool("ls-p1", new, P1, db)) == 503
        db.rollback()
        assert db.query(m.Pool).count() == 1
        group([_srv("i1", "10.0.0.10"), _srv("a1", "10.0.0.66", "adm")])
        pool = m.create_pool("ls-p1", new, {"sub": "a", "project_id": "adm", "role": "admin"}, db)
        assert [(x.instance_id, x.protocol_port) for x in db.query(m.Member).filter_by(pool_id=pool["id"])] == [("i1", 8080)]


# ── NLB: the logical port of a member ─────────────────────────────────────────

def _port(name, ip, net, project="p1", device=None):
    return {"id": name, "logical_port_name": name, "fixed_ip": ip, "network_id": net, "project_id": project, "device_id": device}


@pytest.mark.parametrize("ports, want", [
    ([("a", "net-p1", "p1"), ("b", "net-p2", "p2")], "a"),            # the same address in two projects
    ([("b", "net-p2", "p2"), ("a", "net-p1", "p1")], "a"),
    ([("b", "net-p2", "p2")], None),                                  # only another project has it
    ([("a", "net-p1", "p2"), ("b", "other", "p1")], "a"),             # a shared network: the address is the VIP network's
    ([("a", "other", "p1"), ("b", "net-p2", "p2")], "a"),             # behind a router
    ([("a", "other", "p1"), ("b", "third", "p1")], None),             # cannot be told apart: no check is better than a wrong one
    ([("a", "other", "p1"), ("b", "third", "p1", "i1")], "b"),        # the server of the member decides
])
def test_the_port_of_a_member_is_looked_up_in_the_reach_of_its_load_balancer(m, monkeypatch, ports, want):
    items = [_port("vip-p1", "10.0.0.5", "net-p1")] + [_port(p[0], "10.0.0.10", *p[1:]) for p in ports]
    monkeypatch.setattr(m, "_net", lambda *a, **k: {"items": items})
    with m.SessionLocal() as db:
        lb = db.get(m.LoadBalancer, "lb-p1")
        lb.lb_type, lb.vip_network_id = "NLB", "a name"
        db.add(m.Member(id="m1", pool_id="pool-p1", address="10.0.0.10", protocol_port=80, instance_id="i1"))
        db.commit()
        assert m.lb_state(db, lb)[0]["pools"][0]["members"][0]["port_name"] == want


def test_a_member_without_a_server_on_two_networks_of_the_project_is_not_checked(m, monkeypatch):
    monkeypatch.setattr(m, "_net", lambda *a, **k: {"items": [_port("a", "10.0.0.10", "other"), _port("b", "10.0.0.10", "third")]})
    with m.SessionLocal() as db:
        lb = db.get(m.LoadBalancer, "lb-p1")
        lb.lb_type = "NLB"
        db.add(m.Member(id="m1", pool_id="pool-p1", address="10.0.0.10", protocol_port=80))
        db.commit()
        assert m.lb_state(db, lb)[0]["pools"][0]["members"][0]["port_name"] is None


def _table(headings, rows):
    return json.dumps({"headings": headings, "data": rows})


def _ovn(monkeypatch, lbs, monitors, calls=None):
    from services.load_balancer.app.drivers import ovn_l4

    class Done:
        returncode, stderr = 0, ""

        def __init__(self, out):
            self.stdout = out

    def run(cmd, **k):
        if cmd[0] == "ovn-sbctl":
            return Done(_table(["ip", "port", "protocol", "logical_port", "status"], monitors))
        if "list" in cmd:
            return Done(_table(["name", "protocol", "ip_port_mappings"], [[n, p, ["map", [list(x) for x in mp.items()]]] for n, p, mp in lbs]))
        (calls if calls is not None else []).append(cmd[3:])
        return Done("")
    monkeypatch.setattr(ovn_l4, "run", run)
    return ovn_l4


def test_the_status_of_a_member_is_the_one_of_its_own_port(m, monkeypatch):
    with m.SessionLocal() as db:
        for p in ("p1", "p2"):
            db.get(m.LoadBalancer, f"lb-{p}").lb_type = "NLB"
        db.add(m.Listener(id="ls-p2", load_balancer_id="lb-p2", name="l", protocol="UDP", protocol_port=80, default_pool_id="pool-p2"))
        db.add(m.Pool(id="pool-p2", load_balancer_id="lb-p2", listener_id="ls-p2", name="p", protocol="UDP", lb_algorithm="ROUND_ROBIN"))
        for p in ("p1", "p2"):
            db.add(m.Member(id=f"m-{p}", pool_id=f"pool-{p}", address="10.0.0.10", protocol_port=80))
        db.add(m.Member(id="new", pool_id="pool-p1", address="10.0.0.11", protocol_port=80))
        db.commit()
    _ovn(monkeypatch, [("cloudx-ls-ls-p1", "tcp", {"10.0.0.10": "a:10.0.0.5", "10.0.0.11": "n:10.0.0.5"}), ("cloudx-ls-ls-p2", "udp", {"10.0.0.10": "b:10.0.0.5"}),
                       ("someone-elses", ["set", []], {"10.0.0.10": "a:10.0.0.9"})],
         [["10.0.0.10", 80, "tcp", "a", "online"], ["10.0.0.10", 80, "udp", "a", "offline"],
          ["10.0.0.10", 80, "tcp", "b", "online"], ["10.0.0.10", 80, "udp", "b", "offline"], ["10.0.0.11", 80, "tcp", "n", ["set", []]]])
    m._sync_nlb_status()
    with m.SessionLocal() as db:
        assert {x.id: x.operating_status for x in db.query(m.Member)} == {"m-p1": "ONLINE", "m-p2": "OFFLINE", "new": "ONLINE"}


def test_wrong_ports_of_existing_nlbs_are_put_right_in_one_change_and_only_those(m, monkeypatch):
    state = lambda lid, port: {"id": lid, "protocol": "TCP", "protocol_port": 80, "default_pool_id": "P", "pools": [   # noqa: E731
        {"id": "P", "lb_algorithm": "ROUND_ROBIN", "health_monitor": {"type": "TCP"}, "members": [{"address": "10.0.0.10", "protocol_port": 80, "weight": 1, "port_name": port}]}]}
    calls = []
    ovn_l4 = _ovn(monkeypatch, [("cloudx-ls-wrong", "tcp", {"10.0.0.10": "b:10.0.0.5"}), ("cloudx-ls-right", "tcp", {"10.0.0.10": "a:10.0.0.5"}),
                                ("cloudx-ls-none", "tcp", {"10.0.0.10": "b:10.0.0.5"}), ("cloudx-ls-unwatched", "tcp", {})], [], calls)
    unwatched = state("unwatched", "a")   # no health monitor: nothing to point anywhere
    unwatched["pools"][0]["health_monitor"] = None
    ovn_l4.OVNL4Driver({}).repair_health_checks({"id": "L", "vip_address": "10.0.0.5"}, [state("wrong", "a"), state("right", "a"), state("none", None), state("absent", "a"), unwatched])
    assert calls == [["clear", "load_balancer", "cloudx-ls-wrong", "ip_port_mappings", "--", "set", "load_balancer", "cloudx-ls-wrong", "ip_port_mappings:10.0.0.10=a:10.0.0.5"],
                     ["clear", "load_balancer", "cloudx-ls-none", "ip_port_mappings"]]


def test_the_repair_waits_until_networking_answers(m, monkeypatch):
    done = []

    class Driver:
        def repair_health_checks(self, lb, listeners):
            done.append((lb["id"], listeners[0]["pools"][0]["members"][0]["port_name"]))
    monkeypatch.setattr(m, "_get_driver", lambda lb: Driver())

    def down(*a, **k):
        raise requests.ConnectionError("down")
    with m.SessionLocal() as db:
        db.get(m.LoadBalancer, "lb-p1").lb_type = "NLB"
        db.add(m.Member(id="m1", pool_id="pool-p1", address="10.0.0.10", protocol_port=80))
        db.commit()
    monkeypatch.setattr(m, "_net", down)
    with pytest.raises(requests.ConnectionError):
        m._repair_nlbs()
    assert done == []   # an empty list of ports would take every health check away
    monkeypatch.setattr(m, "_net", lambda *a, **k: {"items": [_port("a", "10.0.0.10", "net-p1")]})
    m._repair_nlbs()
    m._repair_nlbs()    # once per process
    assert done == [("lb-p1", "a")]
