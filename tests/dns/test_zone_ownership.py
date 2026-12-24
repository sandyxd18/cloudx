"""Whose a zone name is: names near other projects' zones, what the resolver may answer, and who reads the platform's records."""
from datetime import timedelta

import pytest


def zone(c, name="example.com", **kw):
    return c.post("/zones", json={"name": name, **kw})


def as_(c, project, role="member", **kw):
    c.who.clear()
    c.who.update(project_id=project, role=role, **kw)


def trusted(c):
    return {z["name"]: z["trusted"] for z in c.get("/internal/state").json()["zones"] if z["kind"] == "user"}


def proof(c, name, found):
    z = c.get(f"/zones/{name}").json()
    assert c.post(f"/internal/zones/{z['id']}/proof", json={"found": found}).status_code == 200


def due(c):
    return [z["name"] for z in c.get("/internal/proofs").json()["zones"]]


def later(c, name, **delta):
    """As if the last check and the start of its failing were longer ago."""
    with c.m.SessionLocal() as db:
        z = db.query(c.m.Zone).filter_by(name=name).one()
        for col in ("created_at", "proof_checked_at", "proof_failed_since"):
            if getattr(z, col):
                setattr(z, col, getattr(z, col) - timedelta(**delta))
        db.commit()


# ── names ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", ["login.example.com", "a.b.example.com", "com.example.com"])
def test_no_zone_below_a_zone_of_another_project(dns, name):
    zone(dns)
    as_(dns, "p2")
    r = zone(dns, name)
    assert r.status_code == 409 and "another project" in r.json()["detail"]
    as_(dns, "p1")
    assert zone(dns, name).status_code == 201


def test_no_zone_above_a_zone_of_another_project(dns):
    zone(dns, "shop.example.co.id")
    as_(dns, "p2")
    assert zone(dns, "co.id").status_code == zone(dns, "example.co.id").status_code == 409
    assert zone(dns, "op.example.co.id").status_code == zone(dns, "myshop.example.co.id").status_code == 201   # only whole labels count


def test_an_admin_may(dns):
    zone(dns)
    as_(dns, "adm", "admin")
    assert zone(dns, "login.example.com").status_code == 201
    assert zone(dns, "0.20.172.in-addr.arpa").status_code == 201


@pytest.mark.parametrize("name", ["0.20.172.in-addr.arpa", "8.b.d.0.1.0.0.2.ip6.arpa", "in-addr.arpa", "home.arpa"])
def test_reverse_zones_and_whole_private_suffixes_are_for_admins(dns, name):
    assert zone(dns, name).status_code == 403


def test_the_domains_above_the_platforms_are_for_admins(dns, monkeypatch):
    monkeypatch.setattr(dns.m.names, "BASE", "cloud.example.com")
    assert zone(dns).status_code == 403
    assert zone(dns, "xample.com").status_code == 201


def test_a_domain_admin_is_no_admin_here(dns):
    as_(dns, "p1", "member", domain_admin=True, domain_id="default")
    assert zone(dns, "0.20.172.in-addr.arpa").status_code == 403


# ── what the resolver answers ──────────────────────────────────────────────────

def test_a_new_zone_is_not_for_the_resolver_until_it_is_proven(dns):
    z = zone(dns).json()
    assert z["proof"] is None and z["verification"] == {
        "name_server": "ns1.cloud.lab", "txt_name": "_cloudx.example.com", "txt_value": f"cloudx-zone={z['id']}"}
    assert trusted(dns) == {"example.com": False} and due(dns) == ["example.com"]
    proof(dns, "example.com", "delegated")
    z = dns.get("/zones/example.com").json()
    assert z["proof"] == "delegated" and "verification" not in z
    assert trusted(dns) == {"example.com": True} and due(dns) == []


def test_the_platforms_zones_are_always_for_the_resolver(dns):
    assert all(z["trusted"] for z in dns.get("/internal/state").json()["zones"])


def test_private_names_need_no_proof(dns):
    assert zone(dns, "corp.internal", scope="internal").json()["proof"] == "private"
    assert zone(dns, "office.home.arpa").json()["proof"] == "private"
    assert zone(dns, "myinternal.org").json()["proof"] is None
    assert due(dns) == ["myinternal.org"]


def test_the_operator_names_the_private_suffixes(dns, monkeypatch):
    monkeypatch.setattr(dns.m.names, "PRIVATE_SUFFIXES", dns.m.names._suffixes("Example-Corp.com., .dev"))
    assert zone(dns, "hr.example-corp.com").json()["proof"] == zone(dns, "x.dev").json()["proof"] == "private"
    assert zone(dns, "a.internal").json()["proof"] is None


def test_an_internal_zone_without_proof_says_so(dns):
    z = zone(dns, "corp.example.com", scope="internal").json()
    assert z["status"] == "UNPROVEN" and "name_server" not in z["verification"]
    serve = lambda serial: dns.post("/internal/served", json={"host": "h", "zones": {z["id"]: {"serial": serial}}})   # noqa: E731
    serve(0)
    assert dns.get("/zones/corp.example.com").json()["status"] == "UNPROVEN"
    proof(dns, "corp.example.com", "txt")
    assert dns.get("/zones/corp.example.com").json()["status"] == "PENDING"
    serve(z["serial"])
    assert dns.get("/zones/corp.example.com").json()["status"] == "ACTIVE"
    assert [z["status"] for z in dns.get("/zones").json()["zones"] if z["name"] == "corp.example.com"] == ["ACTIVE"]


def test_a_zone_below_a_proven_one_of_the_project_is_proven(dns):
    zone(dns)
    zone(dns, "corp.example.com", scope="internal")
    assert trusted(dns) == {"example.com": False, "corp.example.com": False}
    proof(dns, "example.com", "delegated")
    assert dns.get("/zones/corp.example.com").json()["proof"] == "parent"
    assert trusted(dns) == {"example.com": True, "corp.example.com": True}
    dns.delete("/zones/example.com")
    assert trusted(dns) == {"corp.example.com": False}


def test_a_proven_parent_of_another_project_proves_nothing(dns):
    zone(dns, "login.example.com")
    as_(dns, "adm", "admin")
    zone(dns)
    assert trusted(dns) == {"login.example.com": False, "example.com": True}


def test_only_an_admin_says_that_a_zone_is_trusted(dns):
    z = zone(dns).json()
    assert dns.patch("/zones/example.com", json={"trusted": True}).status_code == 403
    as_(dns, "p1", "member", domain_admin=True, domain_id="default")
    assert dns.patch("/zones/example.com", json={"trusted": True}).status_code in (403, 404)
    as_(dns, "adm", "admin")
    r = dns.patch("/zones/example.com", json={"trusted": True}).json()
    assert r["proof"] == "admin" and r["serial"] == z["serial"] and due(dns) == []
    proof(dns, "example.com", "none")   # a check that was under way
    assert dns.get("/zones/example.com").json()["proof"] == "admin"
    assert dns.patch("/zones/example.com", json={"trusted": False}).json()["proof"] is None


def test_the_zones_of_before_keep_working_and_can_be_listed(dns):
    zone(dns)
    zone(dns, "other.org")
    with dns.m.SessionLocal() as db:
        db.query(dns.m.Zone).filter_by(name="example.com").one().proof = "legacy"
        db.commit()
    z = dns.get("/zones/example.com").json()
    assert z["proof"] == "legacy" and "verification" in z and trusted(dns)["example.com"]
    proof(dns, "example.com", "none")
    assert trusted(dns)["example.com"]
    as_(dns, "adm", "admin")
    assert [z["name"] for z in dns.get("/zones?proof=legacy").json()["zones"]] == ["example.com"]
    assert [z["name"] for z in dns.get("/zones?proof=none").json()["zones"]] == ["other.org"]
    assert dns.patch("/zones/example.com", json={"trusted": False}).status_code == 200
    assert not trusted(dns)["example.com"]


def test_when_a_zone_is_looked_at(dns):
    zone(dns)
    proof(dns, "example.com", "none")
    assert due(dns) == []
    later(dns, "example.com", seconds=60)
    assert due(dns) == ["example.com"]           # every minute in the first hour
    later(dns, "example.com", hours=2)
    proof(dns, "example.com", "unknown")
    later(dns, "example.com", minutes=50)
    assert due(dns) == []                        # then every hour
    later(dns, "example.com", minutes=11)
    assert due(dns) == ["example.com"]
    proof(dns, "example.com", "txt")
    later(dns, "example.com", hours=23)
    assert due(dns) == []                        # a proven one every day
    assert dns.post("/zones/example.com/verify").status_code == 202
    assert due(dns) == ["example.com"]           # or when asked to


def test_a_proof_that_is_gone_for_a_week_is_no_proof(dns):
    zone(dns)
    proof(dns, "example.com", "delegated")
    proof(dns, "example.com", "none")
    later(dns, "example.com", days=6)
    proof(dns, "example.com", "none")
    assert trusted(dns)["example.com"]
    proof(dns, "example.com", "delegated")       # back again: the week starts anew
    proof(dns, "example.com", "none")
    later(dns, "example.com", days=8)
    proof(dns, "example.com", "unknown")         # no answer says nothing
    assert trusted(dns)["example.com"]
    proof(dns, "example.com", "none")
    assert not trusted(dns)["example.com"]


def test_what_a_worker_may_report(dns):
    z = zone(dns).json()
    assert dns.post(f"/internal/zones/{z['id']}/proof", json={"found": "admin"}).status_code == 422
    assert dns.post("/internal/zones/nope/proof", json={"found": "txt"}).status_code == 200   # deleted meanwhile
    base = dns.get("/zones/cloud.lab").json()
    assert "verification" not in base and base["proof"] == "platform"
    assert dns.post("/zones/cloud.lab/verify").status_code == 403


# ── the platform's records ─────────────────────────────────────────────────────

def test_everybody_reads_only_the_records_of_their_projects_in_the_platforms_zones(dns, monkeypatch):
    for n, p in ((1, "p1"), (2, "p2")):
        dns.post("/internal/records", json={"owner": f"server:s{n}", "project_id": p, "fqdn": f"db.team{n}.internal.cloud.lab", "records": ["10.0.0.5"], "scope": "internal"})

    def names(zone="internal.cloud.lab"):
        return [r["name"] for r in dns.get(f"/zones/{zone}/recordsets").json()["recordsets"]]
    assert names() == ["db.team1"] and names("cloud.lab") == ["ns1"]
    as_(dns, "p2")
    assert names() == ["db.team2"]
    as_(dns, None)
    assert names() == []
    as_(dns, "adm", "admin")
    assert names() == ["db.team1", "db.team2"]
    monkeypatch.setattr("shared.domain.domain_projects", lambda d: ["p2"])
    as_(dns, "p9", "member", domain_admin=True, domain_id="d2")
    assert names() == ["db.team2"]

