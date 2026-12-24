"""The names of floating IPs, in the reverse zones that an admin made."""
PTR = {"owner": "floating_ip_ptr:1", "project_id": "p1", "fqdn": "9.2.0.192.in-addr.arpa", "type": "PTR", "records": ["mail.example.com"], "scope": "reverse"}


def reverse_zone(c):
    c.who.update(project_id="adm", role="admin")
    assert c.post("/zones", json={"name": "2.0.192.in-addr.arpa"}).status_code == 201
    c.who.update(project_id="p1", role="member")


def test_a_name_goes_to_the_reverse_zone(dns):
    assert dns.post("/internal/records", json=PTR).status_code == 404
    assert dns.get("/internal/records").json()["reverse"] == []
    reverse_zone(dns)
    assert dns.get("/internal/records").json()["reverse"] == ["2.0.192.in-addr.arpa"]
    assert dns.post("/internal/records", json=PTR).json() == {"zone": "2.0.192.in-addr.arpa", "name": "9"}
    assert dns.post("/internal/records", json={**PTR, "records": ["other.example.com"]}).status_code == 200
    dns.who.update(project_id="adm", role="admin")
    rows = dns.get("/zones/2.0.192.in-addr.arpa/recordsets").json()["recordsets"]
    assert [(r["name"], r["records"], r["managed_by"]) for r in rows] == [("9", ["other.example.com."], "floating_ip_ptr:1")]


def test_a_record_of_the_admin_stays(dns):
    reverse_zone(dns)
    dns.who.update(project_id="adm", role="admin")
    dns.put("/zones/2.0.192.in-addr.arpa/recordsets/9/PTR", json={"records": ["gw.example.net"]})
    assert dns.post("/internal/records", json=PTR).status_code == 409


def test_only_a_zone_of_an_admin_counts(dns):
    with dns.m.SessionLocal() as db:   # from before reverse zones were for admins
        db.add(dns.m.Zone(name="2.0.192.in-addr.arpa", project_id="p2", email="h@example.com", proof="legacy"))
        db.commit()
    assert dns.post("/internal/records", json=PTR).status_code == 404
    assert dns.post("/internal/records", json={**PTR, "scope": "public"}).status_code == 400
