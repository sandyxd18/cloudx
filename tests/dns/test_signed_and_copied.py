"""Zones that a worker makes for all name servers: signed ones and copies; keys of secondaries; several name servers."""
from datetime import datetime, timedelta

import pytest

KEY = {"name": "Partner.Key", "secret": "c2VjcmV0c2VjcmV0c2VjcmV0"}


@pytest.fixture
def c(dns, monkeypatch):
    dns.secrets, dns.gone = {}, []

    def keep(name, value):
        dns.secrets[f"s{len(dns.secrets) + 1}"] = value
        return f"s{len(dns.secrets)}"
    monkeypatch.setattr(dns.m.keys, "keep", keep)
    monkeypatch.setattr(dns.m.keys, "drop", lambda *ids: dns.gone.extend(i for i in ids if i))
    dns.ok = lambda m, p, code=200, **b: _ok(dns.request(m, p, json=b if m not in ("GET", "DELETE") else None), code)
    return dns


def _ok(r, code):
    assert r.status_code == code, r.text
    return r.json() if r.content else None


def due(c, host="ctl1"):
    return {z["name"]: z for z in c.ok("GET", f"/internal/files/due?host={host}")["zones"]}


def served(c, name, host="ctl1", serial=None):
    z = c.ok("GET", f"/zones/{name}")
    c.ok("POST", "/internal/served", host=host, zones={z["id"]: {"serial": z["serial"] if serial is None else serial}})
    return c.ok("GET", f"/zones/{name}")["status"]


def signed(c, name="example.com"):
    job = due(c)[name]
    return c.request("PUT", f"/internal/files/{job['id']}", json={"serial": job["serial"], "of": job["of"], "content": "signed text"})


# ── DNSSEC ─────────────────────────────────────────────────────────────────────

def test_a_zone_is_signed_once_for_each_version(c):
    c.ok("POST", "/zones", 201, name="example.com")
    z = c.ok("POST", "/zones/example.com/dnssec", 201)
    assert z["dnssec"]["ds"].startswith(f"{z['dnssec']['key_tag']} 13 2 ") and z["dnssec"]["signed_until"] is None
    assert c.secrets["s1"] not in str(z)
    assert served(c, "example.com") == "PENDING"   # served, but not signed: a DS at the registrar would be too early
    job = due(c)["example.com"]
    assert job["serial"] > z["serial"] and job["key"]["secret_id"] == "s1"   # secondaries may have the unsigned one already
    assert signed(c).status_code == 200 and due(c) == {}
    z = c.ok("GET", "/zones/example.com")
    [s] = [x for x in c.ok("GET", "/internal/state")["zones"] if x["name"] == "example.com"]
    assert s["file"] == z["serial"] == job["serial"] and c.ok("GET", f"/internal/files/{z['id']}") == {"serial": z["serial"], "content": "signed text"}
    assert served(c, "example.com") == "ACTIVE"
    c.ok("POST", "/zones/example.com/recordsets", 201, name="www", type="A", records=["192.0.2.1"])
    assert due(c)["example.com"]["recordsets"] and served(c, "example.com", serial=z["serial"]) == "PENDING"   # served is the version of before


def test_signatures_are_made_again_before_they_end(c):
    c.ok("POST", "/zones", 201, name="example.com")
    c.ok("POST", "/zones/example.com/dnssec", 201)
    signed(c)
    old = c.ok("GET", "/zones/example.com")["serial"]
    with c.m.SessionLocal() as db:
        db.query(c.m.ZoneContent).update({"next_at": datetime.utcnow() - timedelta(seconds=1)})
        db.commit()
    job = due(c)["example.com"]
    assert job["serial"] > old == job["of"]   # a new version, or secondaries would not take it
    c.ok("POST", "/zones/example.com/recordsets", 201, name="www", type="A", records=["192.0.2.1"])
    assert c.request("PUT", f"/internal/files/{job['id']}", json={"serial": job["serial"], "of": job["of"], "content": "x"}).status_code == 409   # without the new record
    assert signed(c).status_code == 200 and c.ok("GET", "/zones/example.com")["serial"] > old


def test_a_failure_is_told_and_not_tried_all_the_time(c):
    c.ok("POST", "/zones", 201, name="example.com")
    zid = c.ok("POST", "/zones/example.com/dnssec", 201)["id"]
    c.ok("PUT", f"/internal/files/{zid}", error="the zone could not be signed: key-manager answered 503")
    assert served(c, "example.com") == "ERROR" and "503" in c.ok("GET", "/zones/example.com")["error"] and due(c) == {}
    with c.m.SessionLocal() as db:
        db.query(c.m.ZoneContent).update({"next_at": datetime.utcnow()})
        db.commit()
    assert signed(c).status_code == 200 and served(c, "example.com") == "ACTIVE"


def test_signing_ends(c):
    c.ok("POST", "/zones", 201, name="example.com")
    zid = c.ok("POST", "/zones/example.com/dnssec", 201)["id"]
    c.ok("POST", "/zones/example.com/dnssec", 409)
    signed(c)
    c.ok("DELETE", "/zones/example.com/dnssec", 204)
    assert c.gone == ["s1"] and due(c) == {} and c.ok("GET", "/zones/example.com")["dnssec"] is None
    assert c.request("PUT", f"/internal/files/{zid}", json={"serial": 9, "of": 9, "content": "late"}).status_code == 404
    c.ok("DELETE", "/zones/example.com/dnssec", 404)
    c.ok("POST", "/zones", 201, name="corp.internal", scope="internal")
    c.ok("POST", "/zones/corp.internal/dnssec", 400)
    c.who["project_id"] = "p2"
    c.ok("POST", "/zones/example.com/dnssec", 404)


# ── copies ─────────────────────────────────────────────────────────────────────

def test_a_zone_is_copied(c):
    z = c.ok("POST", "/zones", 201, name="partner.org", type="secondary", masters=["8.8.4.4"], tsig=KEY)
    assert (z["type"], z["masters"], z["tsig"], z["status"], z["copied_at"]) == ("secondary", ["8.8.4.4"], {"name": "partner.key", "algorithm": "hmac-sha256"}, "PENDING", None)
    job = due(c)["partner.org"]
    assert job["masters"] == ["8.8.4.4"] and job["key"]["secret_id"] == "s1" and job["have"] is None
    assert served(c, "partner.org", serial=0) == "PENDING"
    big = 4_294_967_290   # any number of 32 bits
    c.ok("PUT", f"/internal/files/{z['id']}", serial=big, content="copied text", refresh=5, expire=7200)
    assert due(c) == {} and served(c, "partner.org") == "ACTIVE" and c.ok("GET", "/zones/partner.org")["serial"] == big
    assert c.get("/zones/partner.org/export").text == "copied text"
    c.ok("PUT", f"/internal/files/{z['id']}", serial=3, content="the other server started again", refresh=60, expire=7200)
    assert served(c, "partner.org", serial=big) == "PENDING" and served(c, "partner.org") == "ACTIVE"   # lower is newer here


def test_a_copy_is_not_changed_here(c):
    c.ok("POST", "/zones", 201, name="partner.org", type="secondary", masters=["8.8.4.4"])
    for m, p, b in (("POST", "/recordsets", {"name": "a", "type": "A", "records": ["1.1.1.1"]}), ("PUT", "/recordsets/a/A", {"records": ["1.1.1.1"]}),
                    ("POST", "/import", {"zone_file": "a A 1.1.1.1"}), ("POST", "/secondaries", {"address": "8.8.8.8"}), ("POST", "/dnssec", {})):
        assert "change it there" in c.ok(m, f"/zones/partner.org{p}", 409, **b)["detail"]
    c.ok("GET", "/zones/partner.org/export", 409)
    r = c.post("/internal/records", json={"owner": "port:1", "project_id": "p1", "fqdn": "vm.partner.org", "records": ["10.0.0.1"], "scope": "user"})
    assert r.status_code == 404


def test_the_other_server_changes(c):
    z = c.ok("POST", "/zones", 201, name="partner.org", type="secondary", masters=["8.8.4.4"], tsig=KEY)
    c.ok("PUT", f"/internal/files/{z['id']}", serial=5, content="x")
    c.ok("POST", "/zones/partner.org/refresh", 202)
    assert due(c)["partner.org"]["have"] == 5
    c.ok("PUT", f"/internal/files/{z['id']}", serial=5)   # the same version
    assert due(c) == {}
    z = c.ok("PATCH", "/zones/partner.org", masters=["1.1.1.1"], tsig=None)
    assert z["masters"] == ["1.1.1.1"] and z["tsig"] is None and c.gone == ["s1"] and due(c)["partner.org"]["key"] is None
    c.ok("PUT", f"/internal/files/{z['id']}", error="the zone could not be copied: 1.1.1.1 does not answer")
    assert served(c, "partner.org") == "ERROR"
    [s] = [x for x in c.ok("GET", "/internal/state")["zones"] if x["name"] == "partner.org"]
    assert s["file"] == 5   # goes on with what it has
    with c.m.SessionLocal() as db:
        db.query(c.m.ZoneContent).update({"expires_at": datetime.utcnow()})
        db.commit()
    [s] = [x for x in c.ok("GET", "/internal/state")["zones"] if x["name"] == "partner.org"]
    assert s["file"] == 0   # until its owner's time is over
    c.ok("POST", "/zones", 201, name="mine.org")
    c.ok("PATCH", "/zones/mine.org", 400, masters=["1.1.1.1"])
    c.ok("POST", "/zones/mine.org/refresh", 400)


@pytest.mark.parametrize("body", [{"masters": ["127.0.0.1"]}, {"masters": ["169.254.169.254"]}, {"masters": ["10.0.0.5"]}, {"masters": ["::1"]}, {"masters": ["x.org"]}, {"masters": []}, {},
                                  {"masters": ["8.8.8.8"], "tsig": {"name": 'a" {', "secret": KEY["secret"]}}, {"masters": ["8.8.8.8"], "tsig": {"name": "a", "secret": '";'}},
                                  {"masters": ["8.8.8.8"], "tsig": {**KEY, "algorithm": "hmac-md5"}}, {"type": "primary", "masters": ["8.8.8.8"]}, {"type": "primary", "tsig": KEY}])
def test_servers_and_keys_that_are_not_taken(c, body):
    assert c.post("/zones", json={"name": "partner.org", "type": "secondary", **body}).status_code in (400, 422)
    assert c.secrets == {}


def test_an_admin_allows_a_private_network(c, monkeypatch):
    monkeypatch.setenv("OUTBOUND_ALLOWED_NETWORKS", "10.0.0.0/8")
    c.ok("POST", "/zones", 201, name="ad.corp", type="secondary", scope="internal", masters=["10.0.0.5"])


def test_a_copy_goes_to_another_project(c):
    z = c.ok("POST", "/zones", 201, name="partner.org", type="secondary", masters=["8.8.4.4"])
    c.ok("PUT", f"/internal/files/{z['id']}", serial=5, content="x")
    t = c.ok("POST", "/zones/partner.org/transfers", 201)
    c.who["project_id"] = "p2"
    assert c.ok("POST", f"/transfers/{t['id']}/accept", key=t["key"])["serial"] == 5


# ── keys of secondaries ────────────────────────────────────────────────────────

def test_a_secondary_with_a_key(c):
    c.ok("POST", "/zones", 201, name="example.com")
    a = c.ok("POST", "/zones/example.com/secondaries", 201, address="203.0.113.5", tsig=True)
    b = c.ok("POST", "/zones/example.com/secondaries", 201, address="203.0.113.6")
    assert a["tsig"]["secret"] == c.secrets["s1"] and a["tsig"]["name"].startswith("cloudx-") and b["key_name"] is None and "tsig" not in b
    assert "secret" not in str(c.ok("GET", "/zones/example.com/secondaries"))
    [s] = [x for x in c.ok("GET", "/internal/state")["zones"] if x["name"] == "example.com"]
    assert s["secondaries"] == ["203.0.113.6"] and s["keyed"] == [{"address": "203.0.113.5", "name": a["tsig"]["name"], "secret_id": "s1"}]
    c.ok("POST", "/zones/example.com/dnssec", 201)
    c.ok("DELETE", "/zones/example.com", 204)
    assert sorted(c.gone) == ["s1", "s2"]


# ── who does it, and how many name servers ─────────────────────────────────────

def test_one_worker_does_what_one_is_enough_for(c):
    c.ok("POST", "/zones", 201, name="example.com")
    c.ok("POST", "/zones/example.com/dnssec", 201)
    served(c, "example.com", "ctl2")
    assert due(c, "ctl2") and c.ok("GET", "/internal/records?host=ctl2")["leads"]
    served(c, "example.com", "ctl1")
    assert not due(c, "ctl2") and due(c, "ctl1") and not c.ok("GET", "/internal/records?host=ctl2")["leads"]
    assert c.ok("GET", "/internal/proofs?host=ctl2")["zones"] == [] != c.ok("GET", "/internal/proofs?host=ctl1")["zones"]
    with c.m.SessionLocal() as db:   # ctl1 is off
        db.get(c.m.Node, "ctl1").seen_at = datetime.utcnow() - timedelta(seconds=21)
        db.commit()
    assert due(c, "ctl2")


def test_every_address_is_a_name_server(c, monkeypatch):
    c.ok("POST", "/zones", 201, name="example.com")
    serial = c.ok("GET", "/zones/example.com")["serial"]

    def start(*addresses):
        monkeypatch.setattr(c.m.main, "PUBLIC_ADDRESSES", list(addresses))
        with c.m.SessionLocal() as db:
            c.m.seed(db)
        return {r["name"]: r["records"] for r in c.ok("GET", "/zones/cloud.lab/recordsets")["recordsets"] if r["type"] == "A"}
    assert start("192.0.2.1", "192.0.2.2") == {"ns1": ["192.0.2.1"], "ns2": ["192.0.2.2"]}
    now = c.ok("GET", "/zones/example.com")["serial"]
    assert now > serial and start("192.0.2.1", "192.0.2.2") and c.ok("GET", "/zones/example.com")["serial"] == now   # a new version once
    assert start("192.0.2.9") == {"ns1": ["192.0.2.9"]}
