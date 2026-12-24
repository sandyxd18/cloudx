"""A zone goes to another project with a key that works once; and names that nobody may take."""
from datetime import timedelta

import pytest


@pytest.fixture
def z(dns):
    dns.post("/zones", json={"name": "example.com"})
    dns.put("/zones/example.com/recordsets/www/A", json={"records": ["192.0.2.1"]})
    return dns


def as_(c, pid, role="member"):
    c.who.update(project_id=pid, role=role)
    return c


def offer(c, **body):
    r = c.post("/zones/example.com/transfers", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def take(c, t, key=None):
    return c.post(f"/transfers/{t['id']}/accept", json={"key": key or t["key"]})


def test_hand_over(z):
    t = offer(z)
    assert t["key"] and t["expires_at"] and "key" not in z.get("/transfers").json()["transfers"][0]
    as_(z, "p2")
    assert z.get("/transfers").json()["transfers"] == []   # not named: needs the id and the key
    assert take(z, t, "wrong").status_code == 404
    r = take(z, t)
    assert r.status_code == 200 and r.json()["project_id"] == "p2"
    assert [x["project_id"] for x in z.get("/zones/example.com/recordsets").json()["recordsets"]] == ["p2"]
    assert take(as_(z, "p3"), t).status_code == 404   # once
    assert as_(z, "p1").get("/zones/example.com").status_code == 404
    assert ("dns.zone.transfer", "p2") in [(k, p["project_id"]) for k, p in z.events]


def test_for_one_project(z):
    t = offer(z, project_id="p2")
    assert take(as_(z, "p3"), t).status_code == 404
    assert [x["id"] for x in as_(z, "p2").get("/transfers").json()["transfers"]] == [t["id"]]
    assert take(z, t).status_code == 200


def test_a_new_offer_ends_the_one_before_and_an_offer_can_be_taken_back(z):
    a, b = offer(z), offer(z)
    assert take(as_(z, "p2"), a).status_code == 404
    assert z.delete(f"/transfers/{b['id']}").status_code == 404   # not theirs
    assert as_(z, "p1").delete(f"/transfers/{b['id']}").status_code == 204
    assert take(as_(z, "p2"), b).status_code == 404


def test_an_offer_ends_by_itself(z):
    t = offer(z)
    with z.m.SessionLocal() as db:
        db.get(z.m.Transfer, t["id"]).expires_at -= timedelta(days=30)
        db.commit()
    assert take(as_(z, "p2"), t).status_code == 404 and as_(z, "p1").get("/transfers").json()["transfers"] == []


def test_the_quota_of_the_new_owner_counts(z, quota):
    t = offer(z)
    quota(max_zones=0)
    assert take(as_(z, "p2"), t).status_code == 413
    quota(max_zones=5, max_recordsets=0)
    assert take(z, t).status_code == 413
    quota(max_zones=5, max_recordsets=1)
    assert take(z, t).status_code == 200


def test_names_of_the_old_owners_ports_do_not_go_along(z):
    z.post("/internal/records", json={"owner": "port:1", "project_id": "p1", "fqdn": "vm.example.com", "type": "A", "records": ["10.0.0.5"], "scope": "user"})
    t = offer(z)
    assert take(as_(z, "p2"), t).status_code == 200
    assert [r["name"] for r in z.get("/zones/example.com/recordsets").json()["recordsets"]] == ["www"]


def test_not_to_oneself_and_not_a_zone_of_others(z):
    assert take(z, offer(z)).status_code == 400
    assert as_(z, "p2").post("/zones/example.com/transfers", json={}).status_code == 404
    assert z.post("/zones/cloud.lab/transfers", json={}).status_code == 403


def test_names_that_nobody_may_take(dns):
    assert dns.post("/blacklists", json={"pattern": "x.test"}).status_code == 403
    assert dns.get("/blacklists").status_code == 403
    as_(dns, "adm", "admin")
    for p in ("co.id", "*.gov.example", "*bank*"):
        r = dns.post("/blacklists", json={"pattern": p, "description": "d"})
        assert r.status_code == 201
    assert dns.post("/blacklists", json={"pattern": "co.id"}).status_code == 409
    assert dns.post("/blacklists", json={"pattern": "a b"}).status_code == 422
    as_(dns, "p1")
    for name, code in (("co.id", 403), ("shop.co.id", 201), ("gov.example", 201), ("tax.gov.example", 403), ("my-bank.org", 403)):
        assert dns.post("/zones", json={"name": name}).status_code == code, name
    as_(dns, "adm", "admin")
    assert dns.post("/zones", json={"name": "big-bank.org"}).status_code == 201   # an admin may
    rows = dns.get("/blacklists").json()["blacklists"]
    assert dns.delete(f"/blacklists/{rows[0]['id']}").status_code == 204 and len(dns.get("/blacklists").json()["blacklists"]) == 2
