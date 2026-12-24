"""ACTIVE means that the name servers answer with it."""
from datetime import timedelta

import pytest


@pytest.fixture
def z(dns):
    dns.post("/zones", json={"name": "corp.internal"})
    dns.id = dns.get("/zones/corp.internal").json()["id"]
    return dns


def report(c, host="ctl1", serial=None, error=None, ahead=0):
    serial = c.get("/zones/corp.internal").json()["serial"] + ahead if serial is None else serial
    r = c.post("/internal/served", json={"host": host, "zones": {c.id: {"serial": serial, "error": error}}})
    assert r.status_code == 200
    z = c.get("/zones/corp.internal").json()
    return z["status"], z.get("error")


def test_a_zone_is_active_when_it_is_served(z):
    assert z.get("/zones/corp.internal").json()["status"] == "PENDING"
    assert report(z, serial=1) == ("PENDING", None)
    assert report(z) == ("ACTIVE", None)
    z.post("/zones/corp.internal/recordsets", json={"name": "www", "type": "A", "records": ["10.0.0.1"]})
    assert z.get("/zones/corp.internal").json()["status"] == "PENDING"


def test_a_reason_is_shown_until_it_is_gone(z):
    assert report(z, serial=1, error="bad line 5") == ("ERROR", "bad line 5")
    assert report(z, serial=1, error="bad line 5") == ("ERROR", "bad line 5")
    assert [p["reason"] for k, p in z.events if k == "dns.zone.error"] == ["bad line 5"]   # said once
    z.patch("/zones/corp.internal", json={"ttl": 600})
    assert z.get("/zones/corp.internal").json()["status"] == "PENDING"
    assert report(z) == ("ACTIVE", None)


def test_every_worker_that_lives_has_to_serve_it(z):
    report(z, "ctl2", serial=1)
    assert report(z, "ctl1") == ("PENDING", None)
    assert report(z, "ctl2") == ("ACTIVE", None)
    z.patch("/zones/corp.internal", json={"ttl": 600})
    assert report(z, "ctl1") == ("PENDING", None)
    with z.m.SessionLocal() as db:   # ctl2 is off
        db.get(z.m.Node, "ctl2").seen_at -= timedelta(minutes=5)
        db.commit()
    assert report(z, "ctl1") == ("ACTIVE", None)


def test_zones_that_are_gone_are_no_problem(z):
    assert z.post("/internal/served", json={"host": "ctl1", "zones": {"x": {"serial": 1, "error": None}}}).status_code == 200
    report(z)
    assert z.delete("/zones/corp.internal").status_code == 204


def test_the_serial_always_goes_up(z):
    seen = [z.get("/zones/corp.internal").json()["serial"]]
    for i in range(5):
        z.put("/zones/corp.internal/recordsets/www/A", json={"records": [f"10.0.0.{i}"]})
        seen.append(z.get("/zones/corp.internal").json()["serial"])
    assert seen == sorted(set(seen))
