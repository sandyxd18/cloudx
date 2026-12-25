"""Records by name and type, what a zone cannot hold, descriptions and the search. What the API takes, BIND has to load."""
import shutil
import subprocess

import pytest


def rec(c, name, rtype, *values, zone="example.com", **kw):
    return c.put(f"/zones/{zone}/recordsets/{name}/{rtype}", json={"records": list(values), **kw})


@pytest.fixture
def z(dns):
    assert dns.post("/zones", json={"name": "example.com"}).status_code == 201
    return dns


def test_a_record_is_named_by_name_and_type(z):
    assert rec(z, "www", "a", "192.0.2.1").status_code == 201
    r = rec(z, "www", "A", "192.0.2.2", ttl=600, description="web")
    assert (r.status_code, r.json()["records"], r.json()["ttl"], r.json()["description"]) == (200, ["192.0.2.2"], 600, "web")
    assert z.get("/zones/example.com/recordsets/www/A").json()["id"] == r.json()["id"]
    assert rec(z, "@", "MX", "10 mail.example.net").status_code == 201
    assert z.delete("/zones/example.com/recordsets/WWW/a").status_code == 204
    assert z.get("/zones/example.com/recordsets/www/A").status_code == 404
    assert [r["type"] for r in z.get("/zones/example.com/recordsets").json()["recordsets"]] == ["MX"]


def test_a_name_may_be_written_in_full(z):
    r = z.post("/zones/example.com/recordsets", json={"name": "WWW.Example.com.", "type": "A", "records": ["192.0.2.1"]})
    assert r.json()["name"] == "www"
    assert z.post("/zones/example.com/recordsets", json={"name": "example.com.", "type": "A", "records": ["192.0.2.1"]}).json()["name"] == "@"
    assert z.post("/zones/example.com/recordsets", json={"name": "www.example.org.", "type": "A", "records": ["192.0.2.1"]}).status_code == 400


def test_a_ttl_and_a_description_can_be_taken_away(z):
    rid = rec(z, "www", "A", "192.0.2.1", ttl=600, description="web").json()["id"]
    url = f"/zones/example.com/recordsets/{rid}"
    assert z.get(url).json()["id"] == rid and z.get("/zones/example.com/recordsets/nope").status_code == 404
    assert z.put(url, json={"records": ["192.0.2.2"]}).json()["ttl"] == 600   # not named: stays
    out = z.put(url, json={"records": ["192.0.2.2"], "ttl": None, "description": None}).json()
    assert (out["ttl"], out["description"]) == (None, None)
    assert z.patch("/zones/example.com", json={"description": "shop"}).json()["description"] == "shop"
    assert z.patch("/zones/example.com", json={"description": None}).json()["description"] is None


def test_saving_the_same_again_is_no_new_version(z):
    rec(z, "www", "A", "192.0.2.1")
    before = z.get("/zones/example.com").json()["serial"]
    rec(z, "www", "A", "192.0.2.1")
    assert z.get("/zones/example.com").json()["serial"] == before


GOOD = [
    ("@", "CAA", '0 issue "letsencrypt.org"'), ("host", "SSHFP", "4 2 " + "ab" * 32), ("_443._tcp", "TLSA", "3 1 1 " + "0b" * 32),
    ("@", "HTTPS", '1 . alpn="h2,h3" ipv4hint=192.0.2.1'), ("_dns", "SVCB", "1 dns.example.com. alpn=dot port=853"),
    ("_foo", "SVCB", "0 other.example.net."), ("num", "NAPTR", '100 10 "u" "E2U+sip" "!^.*$!sip:a@example.com!" .'),
    ("_abc", "CNAME", "_def.acm-validations.example."), ("null", "MX", "0 ."), ("_x._tcp", "SRV", "0 0 0 ."), ("a_b", "A", "192.0.2.1"),
    ("txt", "TXT", "a" * 199 + "\\" + 'b"' * 300), ("sub", "NS", "ns.example.net"), ("*.wild", "A", "192.0.2.1"), ("many", "A", *[f"10.0.0.{i}" for i in range(100)]),
    ("sub", "DS", "12345 13 2 " + "ab" * 32),
]
BAD = [
    ("*", "NS", "ns.example.net"), ("*.x", "NS", "ns.example.net"), ("@", "NS", "ns1.cloud.lab"), ("@", "NS", "ns2.example.com"),
    ("many", "A", *[f"10.0.1.{i}" for i in range(101)]), (".".join(["a" * 60] * 4), "A", "192.0.2.1"), ("_dns", "SVCB", "1 dns.example.com. port=853"),
    ("_dns", "SVCB", "1 dns.example.com. alpn=h2"), ("@", "CAA", "letsencrypt.org"), ("@", "CAA", '0 issue "x"\nwww IN A 1.1.1.1'), ("h", "SSHFP", "4 2 xyz"),
    ("@", "SOA", "a. b. 1 1 1 1 1"), ("x", "RRSIG", "x"), ("@", "DS", "12345 13 2 " + "ab" * 32), ("nods", "DS", "12345 13 2 " + "ab" * 32),
]


@pytest.mark.skipif(not shutil.which("named-checkzone"), reason="needs bind9-utils")
def test_bind_loads_what_the_api_takes(z, tmp_path):
    for name, rtype, *values in GOOD:
        r = rec(z, name, rtype, *values)
        assert r.status_code == 201, (name, rtype, r.text)
    f = tmp_path / "zone"
    f.write_text(z.get("/zones/example.com/export").text)
    out = subprocess.run(["named-checkzone", "-k", "ignore", "-i", "local", "example.com", str(f)], capture_output=True, text=True)
    assert out.returncode == 0, out.stdout


def test_what_bind_would_refuse_is_refused_when_asked(z):
    for name, rtype, *values in BAD:
        r = rec(z, name, rtype, *values)
        assert r.status_code == 400, (name, rtype, r.text)


def test_more_name_servers_at_the_top_of_a_zone(z):
    assert rec(z, "@", "NS", "ns.partner.example").status_code == 201
    assert rec(z, "ns2", "A", "192.0.2.2").status_code == 201
    assert rec(z, "@", "NS", "ns.partner.example", "ns2.example.com").status_code == 200
    r = z.delete("/zones/example.com/recordsets/ns2/A")   # its address is needed
    assert r.status_code == 409 and "ns2" in r.json()["detail"]
    assert "@ IN NS ns2.example.com.\n" in z.get("/zones/example.com/export").text


@pytest.mark.parametrize("email", ["a(b@example.com", "a@b@c.com", "a b@example.com", "x" * 64 + "@example.com", "a@b..com", "a@-x.com"])
def test_an_address_that_breaks_the_zone_is_refused(dns, email):
    assert dns.post("/zones", json={"name": "example.com", "email": email}).status_code == 422
    dns.post("/zones", json={"name": "example.com", "email": "first.last+dns@example.com"})
    assert dns.patch("/zones/example.com", json={"email": email}).status_code == 422


def test_the_search_goes_through_the_zones_that_one_sees(z):
    rec(z, "www", "A", "192.0.2.1", description="shop front")
    rec(z, "mail", "MX", "10 www.example.net")
    z.who["project_id"] = "p2"
    z.post("/zones", json={"name": "other.org"})
    rec(z, "www", "A", "192.0.2.9", zone="other.org")
    z.who["project_id"] = "p1"
    find = lambda **q: [(r["name"], r["type"], r["zone_name"]) for r in z.get("/recordsets", params=q).json()["recordsets"]]   # noqa: E731
    assert find(q="www") == [("mail", "MX", "example.com"), ("www", "A", "example.com")]
    assert find(q="www.example.com") == [("www", "A", "example.com")]
    assert find(q="192.0.2", type="a") == [("www", "A", "example.com")]
    assert find(q="shop") == [("www", "A", "example.com")]
    assert find(q="%") == [] and find(q="192.0.2.9") == []
    r = z.get("/recordsets", params={"q": "www", "limit": 1}).json()
    assert len(r["recordsets"]) == 1 and r["truncated"] is True
    assert [x["name"] for x in z.get("/zones", params={"name": "exam"}).json()["zones"]] == ["example.com"]


def test_a_change_is_told(z):
    rec(z, "www", "A", "192.0.2.1")
    z.delete("/zones/example.com/recordsets/www/A")
    z.delete("/zones/example.com")
    assert [k for k, _ in z.events] == ["dns.zone.create", "dns.zone.update", "dns.zone.update", "dns.zone.delete"]
    assert all(p["zone_id"] and p["name"] == "example.com" and p["project_id"] == "p1" for _, p in z.events)
    assert z.events[1][1]["change"] == "www A"


def test_an_action_can_be_closed(z, monkeypatch):
    from shared import policy
    monkeypatch.setattr(policy, "check", lambda action, token, rules=None: (_ for _ in ()).throw(policy.HTTPException(403, action)) if action == "dns:recordset:delete" else None)
    rec(z, "www", "A", "192.0.2.1")
    assert z.delete("/zones/example.com/recordsets/www/A").json()["detail"] == "dns:recordset:delete"
