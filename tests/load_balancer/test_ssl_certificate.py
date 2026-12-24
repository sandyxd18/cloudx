"""Certificates of load balancers: what is taken, where the key is, who gets it, how one is replaced, and when it can go."""
import hashlib
import subprocess
from datetime import timedelta

import pytest
from tests.networking_peer import OWNER
from tests.pem import cert_pem, key_pem, make, pair, weak_key


@pytest.fixture
def web(lbs):
    """An ALB, and what one does with its certificates."""
    lbs.lb = lbs.alb()
    at = f"/load-balancers/{lbs.lb['id']}"
    lbs.upload = lambda status=201, name="c", **pem: lbs.ok("POST", f"{at}/certificates", status, name=name, **(pem or pair()))
    lbs.take = lambda container, status=201, **kw: lbs.ok("POST", f"{at}/certificates", status, container_id=container, **kw)
    lbs.renew = lambda cert, status=200, **body: lbs.ok("PUT", f"{at}/certificates/{cert}", status, **body)
    lbs.drop = lambda cert, status=204: lbs.ok("DELETE", f"{at}/certificates/{cert}", status)
    lbs.certificates = lambda: {c["id"]: c for c in lbs.ok("GET", f"{at}/certificates")["certificates"]}
    lbs.https = lambda cert, status=201, port=443, **kw: lbs.ok("POST", f"{at}/listeners", status, name=f"s{port}", protocol="HTTPS", protocol_port=port, certificate_id=cert, **kw)
    lbs.pem = lambda cert, host="node1": lbs.agent(host, what=f"/certificates/{cert}")["pem"]
    return lbs


def rows(lbs):
    with lbs.m.SessionLocal() as db:
        return db.query(lbs.m.LBCertificate).all()


def old(lbs, i="old", **pem):
    """A certificate as an older version stored it."""
    pem = pem or pair("old", days=20)
    with lbs.m.SessionLocal() as db:
        db.add(lbs.m.LBCertificate(id=i, load_balancer_id=lbs.lb["id"], name="old cert", **pem))
        db.commit()
    return pem


# ── Where the key is ──────────────────────────────────────────────────────────

def test_an_uploaded_key_is_in_key_manager_and_the_node_asks_for_it(web):
    pem = pair(names=("www.example.com", "example.com"))
    cert = web.upload(**pem)
    assert "PRIVATE" not in str(cert) and cert["dns_names"] == ["www.example.com", "example.com"] and cert["not_after"]
    (row,) = rows(web)
    assert row.certificate_pem is row.private_key_pem is None and row.container_id == cert["container_id"]
    assert web.km.secrets() == {"c-certificate": pem["certificate_pem"], "c-private_key": pem["private_key_pem"]} and web.km.consumers() == {(cert["container_id"], cert["id"])}
    ls = web.https(cert["id"])
    assert "PRIVATE" not in str(ls) and "/var/lib" not in str(ls)
    (got,) = web.works()[0]["listeners"]
    (file,) = got["certificates"]
    assert "PRIVATE" not in str(got) and file["path"].startswith(f"/var/lib/cloudx/lb/{web.lb['id']}/{cert['id']}-") and got["ssl_cert_path"] == file["path"]
    assert web.pem(cert["id"]) == pem["certificate_pem"] + pem["private_key_pem"] and hashlib.sha256(web.pem(cert["id"]).encode()).hexdigest() == file["digest"]


def test_a_node_gets_the_keys_of_its_own_load_balancers_only(web):
    cert = web.upload()["id"]
    web.agent("node1", what=f"/certificates/{cert}")
    for path, headers, status in ((f"/internal/lb-agent/node2/certificates/{cert}", {"X-Internal-Token": "s3cret"}, 404), ("/internal/lb-agent/node1/certificates/x", {"X-Internal-Token": "s3cret"}, 404)):
        assert web.client.get(path, headers=headers).status_code == status


def test_a_worker_of_an_older_version_still_gets_the_key_with_the_rest(web):
    pem = pair()
    web.https(web.upload(**pem)["id"])
    ask = lambda: web.agent("node1")["load_balancers"][0]["listeners"][0]   # noqa: E731
    assert ask()["ssl_pem"] == pem["certificate_pem"] + pem["private_key_pem"]
    web.km.down = True
    assert "ssl_pem" not in ask() and ask()["ssl_cert_path"]   # what is on its disk goes on


def test_without_key_manager_nothing_new_is_taken_and_nothing_is_left_behind(web, monkeypatch):
    web.km.down = True
    assert "key-manager" in web.upload(503)["detail"]
    web.km.down = False
    real = web.m.keys.catalog.url

    def without(service):
        if service == "key-manager":
            raise web.m.keys.catalog.CatalogError("not in the catalog")
        return real(service)
    monkeypatch.setattr(web.m.keys.catalog, "url", without)
    assert "key-manager" in web.upload(503)["detail"]
    assert web.certificates() == {}


def test_a_node_that_asks_while_key_manager_is_away_hears_why(web):
    cert = web.upload()["id"]
    web.km.down = True
    r = web.client.get(f"/internal/lb-agent/node1/certificates/{cert}", headers={"X-Internal-Token": "s3cret"})
    assert r.status_code == 503 and "key-manager" in r.json()["detail"]


# ── What is taken ─────────────────────────────────────────────────────────────

def signed_with_sha1(tmp_path):
    """The library of the tests does not make one any more."""
    run = lambda line: subprocess.run(["openssl", *line.split()], cwd=tmp_path, check=True, capture_output=True)   # noqa: E731
    run("req -x509 -newkey rsa:2048 -nodes -keyout ca.key -out ca.pem -days 9 -subj /CN=ca")
    run("req -newkey rsa:2048 -nodes -keyout key.pem -out req.pem -subj /CN=old")
    run("x509 -req -in req.pem -CA ca.pem -CAkey ca.key -CAcreateserial -days 9 -sha1 -out cert.pem")
    return {"certificate_pem": (tmp_path / "cert.pem").read_text(), "private_key_pem": (tmp_path / "key.pem").read_text()}


def test_a_pair_that_haproxy_cannot_load_is_refused(web, tmp_path):
    one, two = pair(), pair()
    for bad in ({**one, "certificate_pem": "x"}, {**one, "private_key_pem": "x"}, {**one, "private_key_pem": two["private_key_pem"]}, pair(days=-1),
                pair(key=weak_key()), signed_with_sha1(tmp_path),
                {**one, "container_id": "ctr-1"}, {"certificate_pem": one["certificate_pem"]}):
        assert web.upload(422, **bad)["detail"]
    assert web.certificates() == {} and web.km.secrets() == {}


def test_the_chain_goes_along(web):
    ca = make("ca", ca=True)
    leaf, key = make("www", issuer=ca)
    cert = web.upload(certificate_pem=cert_pem(leaf) + cert_pem(ca[0]), private_key_pem=key_pem(key))
    assert web.km.secrets() == {"c-certificate": cert_pem(leaf), "c-intermediates": cert_pem(ca[0]), "c-private_key": key_pem(key)}
    assert web.pem(cert["id"]) == cert_pem(leaf) + cert_pem(ca[0]) + key_pem(key)


def test_a_container_of_the_user(web):
    ca = make("ca", ca=True)
    leaf, key = make("www", issuer=ca, names=("a.test",))
    mine = web.km.container(certificate=cert_pem(leaf), private_key=key_pem(key, "pass"), private_key_passphrase="pass", intermediates=cert_pem(ca[0]))
    cert = web.take(mine)
    assert cert["name"] == "theirs" and cert["container_id"] == mine and web.km.consumers() == {(mine, cert["id"])}
    assert web.pem(cert["id"]) == cert_pem(leaf) + cert_pem(ca[0]) + key_pem(key)   # haproxy has nobody to ask for the password
    web.drop(cert["id"])
    assert web.km.containers() == [mine] and not web.km.consumers()   # it is theirs: it stays


def test_a_container_that_cannot_be_used_is_let_go(web):
    one, two = pair(), pair()
    parts = lambda **kw: {"certificate": one["certificate_pem"], "private_key": one["private_key_pem"], **kw}   # noqa: E731
    wrong, locked = web.km.container(**parts(private_key=two["private_key_pem"])), web.km.container(**parts(private_key=key_pem(make()[1], "x")))
    bare, foreign = web.km.container(certificate=one["certificate_pem"]), web.km.container(project="p1", user="u1", **parts())
    for container, status in ((wrong, 400), (locked, 400), (bare, 400), (foreign, 404), ("ctr-nope", 404)):
        assert web.take(container, status)["detail"], container
    assert web.certificates() == {} and not web.km.consumers()


# ── In use ────────────────────────────────────────────────────────────────────

def test_a_certificate_in_use_stays_and_a_listener_can_take_another(web):
    one, two, three = (web.upload(name=n)["id"] for n in "abc")
    ls = web.https(one, sni_certificate_ids=[three])
    assert {i: c["listeners"] for i, c in web.certificates().items()} == {one: [ls["id"]], two: [], three: [ls["id"]]}
    web.drop(one, 409)
    web.drop(three, 409)
    web.ok("PUT", f"/listeners/{ls['id']}", 400, certificate_id=None)
    web.ok("PUT", f"/listeners/{ls['id']}", certificate_id=two, sni_certificate_ids=None)
    web.drop(one)
    web.drop(one, 404)
    web.drop(three)
    assert len(web.km.containers()) == 1 and set(web.km.secrets()) == {"b-certificate", "b-private_key"}


def test_one_that_key_manager_cannot_let_go_stays(web):
    cert = web.upload()["id"]
    web.km.down = True
    web.drop(cert, 503)
    assert cert in web.certificates()


def test_a_load_balancer_takes_its_keys_with_it(web):
    mine = web.km.container(**{k.removesuffix("_pem"): v for k, v in pair().items()})
    web.https(web.upload()["id"])
    web.take(mine)
    web.km.down = True
    web.ok("DELETE", f"/load-balancers/{web.lb['id']}", 202)
    web.agent("node1", "POST", "/report", json={"applied": {}, "running": []})
    (left,) = web.ok("GET", "/load-balancers")["load_balancers"]
    assert left["provisioning_status"] == "PENDING_DELETE" and "key-manager" in left["status_reason"]
    web.km.down = False
    web.agent("node1", "POST", "/report", json={"applied": {}, "running": []})
    assert web.ok("GET", "/load-balancers")["load_balancers"] == [] and web.km.containers() == [mine] and not web.km.consumers()


# ── Renewal ───────────────────────────────────────────────────────────────────

def test_a_renewed_certificate_is_the_same_one_for_its_listeners(web):
    cert = web.upload(**pair(days=10))
    ls = web.https(cert["id"])
    (before,) = web.works()
    new = pair("new", days=80, names=("new.test",))
    got = web.renew(cert["id"], **new)
    assert got["id"] == cert["id"] and got["name"] == "c" and got["not_after"] > cert["not_after"] and got["container_id"] != cert["container_id"]
    (after,) = web.works()
    assert after["lb"]["revision"] == before["lb"]["revision"] + 1 and after["listeners"][0]["id"] == ls["id"]
    assert after["listeners"][0]["certificates"][0]["path"] != before["listeners"][0]["certificates"][0]["path"]
    assert web.pem(cert["id"]) == new["certificate_pem"] + new["private_key_pem"] and web.km.containers() == [got["container_id"]]
    web.renew(cert["id"], 422, certificate_pem="x", private_key_pem="y")
    assert web.km.containers() == [got["container_id"]] and web.renew(cert["id"], name="d")["name"] == "d"


def test_from_an_uploaded_one_to_a_container_and_to_the_same_again(web):
    cert = web.upload()["id"]
    mine = web.km.container(**{k.removesuffix("_pem"): v for k, v in pair().items()})
    for _ in range(2):
        assert web.renew(cert, container_id=mine)["container_id"] == mine
        assert web.km.containers() == [mine] and web.km.consumers() == {(mine, cert)}
    web.renew(cert, **pair())
    assert mine in web.km.containers() and all(c != mine for c, _ in web.km.consumers())


def test_another_project_sees_none_of_it(web):
    cert = web.upload()["id"]
    web.as_(OWNER)
    web.renew(cert, 404, name="x")
    web.ok("GET", f"/load-balancers/{web.lb['id']}/certificates/{cert}", 404)


# ── Several names on one port, and what is spoken ─────────────────────────────

def test_a_listener_serves_several_certificates(web):
    a, b, c = (web.upload(name=n)["id"] for n in "abc")
    ls = web.https(a, sni_certificate_ids=[b, c, b])
    assert ls["sni_certificate_ids"] == [b, c]
    (got,) = web.works()[0]["listeners"]
    assert [x["id"] for x in got["certificates"]] == [a, b, c]
    web.ok("PUT", f"/listeners/{ls['id']}", 404, sni_certificate_ids=["nope"])
    assert web.ok("PUT", f"/listeners/{ls['id']}", name="x")["sni_certificate_ids"] == [b, c]
    assert web.ok("PUT", f"/listeners/{ls['id']}", sni_certificate_ids=None)["sni_certificate_ids"] is None


def test_tls_options(web):
    ls = web.https(web.upload()["id"])
    assert (ls["tls_min_version"], ls["tls_ciphers"], ls["http2"]) == ("1.2", None, True)
    put = lambda status=200, **kw: web.ok("PUT", f"/listeners/{ls['id']}", status, **kw)   # noqa: E731
    got = put(tls_min_version="1.3", tls_ciphers=["TLS_AES_128_GCM_SHA256"], http2=False)
    assert (got["tls_min_version"], got["tls_ciphers"], got["http2"]) == ("1.3", ["TLS_AES_128_GCM_SHA256"], False)
    assert "1.2" in put(400, tls_min_version=None)["detail"]                     # no cipher for TLS 1.2 is left
    assert put(400, tls_ciphers=["ECDHE-RSA-AES128-GCM-SHA256"])["detail"]    # does nothing with 1.3
    put(422, tls_ciphers=["RC4-MD5"])
    put(422, tls_min_version="1.0")
    got = put(tls_min_version=None, tls_ciphers=None, http2=None)
    assert (got["tls_min_version"], got["tls_ciphers"], got["http2"]) == ("1.2", None, True)


@pytest.mark.parametrize("option", [{"tls_min_version": "1.3"}, {"tls_ciphers": ["TLS_AES_128_GCM_SHA256"]}, {"http2": False}, {"sni_certificate_ids": []}])
def test_tls_options_need_a_listener_that_speaks_tls(lbs, option):
    alb, nlb = lbs.alb(), lbs.nlb("n")
    for port, (lb, protocol) in enumerate(((alb, "HTTP"), (alb, "TCP"), (nlb, "HTTPS")), 80):
        body = {"name": "x", "protocol": protocol, "protocol_port": port, **option}
        assert lbs.client.post(f"/load-balancers/{lb['id']}/listeners", json=body).status_code == (201 if option == {"sni_certificate_ids": []} else 400)


# ── TLS to the members ────────────────────────────────────────────────────────

def test_a_pool_speaks_tls_to_its_members(web):
    ca = cert_pem(make("ca", ca=True)[0])
    ls = web.https(web.upload()["id"])
    make_pool = lambda status=201, **kw: web.ok("POST", f"/listeners/{ls['id']}/pools", status, name="p", protocol_port=443, **kw)   # noqa: E731
    for bad, status in (({"member_ca_pem": ca}, 400), ({"member_tls_name": "a.test"}, 400), ({"member_tls": True, "member_ca_pem": "x"}, 422), ({"member_tls": True, "member_tls_name": "a b"}, 422)):
        make_pool(status, **bad)
    pool = make_pool(member_tls=True, member_ca_pem=ca, member_tls_name="a.test")
    assert pool["member_tls"] and pool["has_member_ca"] and pool["member_tls_name"] == "a.test" and "BEGIN" not in str(pool)
    (got,) = web.works()[0]["listeners"][0]["pools"]
    assert got["member_ca_pem"] == ca and got["member_ca_path"] == f"/var/lib/cloudx/lb/{web.lb['id']}/{pool['id']}-ca.pem"
    put = lambda status=200, **kw: web.ok("PUT", f"/pools/{pool['id']}", status, **kw)   # noqa: E731
    assert put(member_ca_pem=None)["has_member_ca"] is False
    assert put(member_tls=False) | {"x": 1} and put()["member_tls_name"] is None
    put(400, member_tls_name="b.test")


def test_an_nlb_does_not_speak_tls(lbs):
    nlb = lbs.nlb()
    ls = lbs.ok("POST", f"/load-balancers/{nlb['id']}/listeners", 201, name="t", protocol="TCP", protocol_port=443)
    lbs.ok("POST", f"/listeners/{ls['id']}/pools", 400, name="p", protocol_port=443, member_tls=True)


# ── From before 2.0 ───────────────────────────────────────────────────────────

def test_keys_in_the_database_move_to_key_manager(web, monkeypatch):
    pem = old(web)
    web.https("old")
    assert web.certificates()["old"]["not_after"] and web.pem("old") == pem["certificate_pem"] + pem["private_key_pem"]
    path = lambda: web.works()[0]["listeners"][0]["certificates"][0]   # noqa: E731
    before, c = path(), web.m.controller
    c.move_keys()
    assert rows(web)[0].private_key_pem and not web.km.containers()   # another controller may still be of the old version
    monkeypatch.setattr(c, "KEY_MOVE_DELAY", 0)
    web.km.down = True
    with pytest.raises(Exception, match="key-manager"):
        c.move_keys()
    web.km.down = False
    c.move_keys()
    c.move_keys()
    (row,) = rows(web)
    assert row.certificate_pem is row.private_key_pem is None and web.km.consumers() == {(row.container_id, "old")} and len(web.km.containers()) == 1
    assert path() == before and web.pem("old") == pem["certificate_pem"] + pem["private_key_pem"]   # haproxy does not notice


def test_an_old_certificate_that_is_broken_stays_where_it_is(web, monkeypatch):
    old(web, "bad", certificate_pem="CERT", private_key_pem="KEY")
    old(web)
    monkeypatch.setattr(web.m.controller, "KEY_MOVE_DELAY", 0)
    web.m.controller.move_keys()
    assert {r.id: bool(r.private_key_pem) for r in rows(web)} == {"bad": True, "old": False}
    assert web.certificates()["bad"]["not_after"] is None


def test_an_old_certificate_can_be_renewed_and_deleted(web):
    old(web)
    old(web, "old2")
    web.renew("old", **pair())
    web.drop("old2")
    (row,) = rows(web)
    assert row.private_key_pem is None and len(web.km.containers()) == 1


# ── Before it expires ─────────────────────────────────────────────────────────

def test_it_says_30_7_and_1_days_before_once(web, monkeypatch):
    c, start = web.m.controller, web.m.controller.now()
    used, unused = web.upload(**pair(days=40)), web.upload(**pair(days=5))
    ls = web.https(used["id"])
    assert unused["id"] != used["id"]

    def on_day(n):
        monkeypatch.setattr(c, "now", lambda: start + timedelta(days=n))
        web.events.clear()
        c.expiring()
        c.expiring()
        return [(kind, e["certificate_id"], e["days"]) for kind, e in web.events]
    kind = "load_balancer.certificate_expiring"
    assert [on_day(n) for n in (1, 11.5, 12.5, 34.5, 38.5, 39.5, 41)] == [[], [(kind, used["id"], 29)], [], [(kind, used["id"], 6)], [], [(kind, used["id"], 1)], []]
    monkeypatch.setattr(c, "now", lambda: start)
    web.renew(used["id"], **pair(days=20))
    web.events.clear()
    c.expiring()
    ((_, event),) = web.events
    assert event["id"] == web.lb["id"] and event["listeners"] == [ls["id"]] and event["project_id"] == "p2" and event["certificate_name"] == "c" and event["not_after"]
