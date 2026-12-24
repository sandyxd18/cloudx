"""What a load balancer accepts, serves and measures: certificates, client certificates, members of a server group, health checks."""
import datetime as dt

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
def m(plain):
    m = plain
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
        assert m.create_listener("lb-p1", _https(m), P1, db)["certificate_id"] == "cert-p1"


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
        state = m.state.tree(db, db.get(m.LoadBalancer, "lb-p1"), with_pem=True)
        assert [ls["id"] for ls in state] == ["ls-p1"]
        assert m.state._files(db, db.get(m.Listener, "old"), True)["ssl_cert_path"] is None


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
    m.controller.warn_about_listeners()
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
    monkeypatch.setattr(w, "pid_of", lambda d, what="haproxy": 42 if ran and what == "haproxy" else None)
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
