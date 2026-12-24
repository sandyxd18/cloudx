"""Zone files in and out."""
import pytest

FILE = """\
$ORIGIN example.com.
$TTL 1h ; one hour
@ IN SOA ns.old.net. host.example.com. ( 2026010101 ; serial
        3600 600
        1209600 300 )
        IN NS ns.old.net.
        IN MX 10 mail
@       300 IN TXT "v=spf1 " "include:x.org ; -all"
www     A 192.0.2.1
        A 192.0.2.2
mail.example.com. IN 600 A 192.0.2.3
$ORIGIN eu.example.com.
app 2d IN CNAME www.example.com.
"""


def load(c, text, zone="example.com", **kw):
    return c.post(f"/zones/{zone}/import", json={"zone_file": text, **kw})


def records(c, zone="example.com"):
    return {(r["name"], r["type"]): (r["records"], r["ttl"]) for r in c.get(f"/zones/{zone}/recordsets").json()["recordsets"]}


@pytest.fixture
def z(dns):
    dns.post("/zones", json={"name": "example.com"})
    return dns


def test_import(z):
    r = load(z, FILE)
    assert r.status_code == 200, r.text
    assert (r.json()["created"], r.json()["updated"], r.json()["deleted"]) == (5, 0, 0)
    assert [i["line"] for i in r.json()["ignored"]] == [3, 6]   # SOA and the old name server
    assert records(z) == {
        ("@", "MX"): (["10 mail.example.com."], 3600), ("@", "TXT"): (["v=spf1 include:x.org ; -all"], None), ("www", "A"): (["192.0.2.1", "192.0.2.2"], 3600),
        ("mail", "A"): (["192.0.2.3"], 600), ("app.eu", "CNAME"): (["www.example.com."], 172800)}
    before = z.get("/zones/example.com").json()["serial"]
    assert load(z, FILE).json()["unchanged"] == 5 and z.get("/zones/example.com").json()["serial"] == before


def test_every_bad_line_is_named_and_nothing_changes(z):
    r = load(z, """\
www A 192.0.2.1
bad A 999.1.1.1
$INCLUDE /etc/passwd
x TXT "open
y HINFO a b
z.example.org. A 192.0.2.1
www CNAME example.net.
q CH A 1.1.1.1
""")
    assert r.status_code == 400
    assert [e["line"] for e in r.json()["errors"]] == [2, 3, 4, 5, 6, 7, 8] and all(e["reason"] for e in r.json()["errors"])
    assert "line 2" in r.json()["detail"] and records(z) == {}


def test_import_adds_and_replaces_only_what_the_file_has(z):
    load(z, "a A 192.0.2.1\nb A 192.0.2.2\n")
    r = load(z, "a A 192.0.2.9\nc A 192.0.2.3\n").json()
    assert (r["created"], r["updated"], r["deleted"]) == (1, 1, 0) and set(records(z)) == {("a", "A"), ("b", "A"), ("c", "A")}
    r = load(z, "a CNAME example.net.\n", replace=True).json()
    assert (r["created"], r["deleted"]) == (1, 3) and set(records(z)) == {("a", "CNAME")}


def test_automatic_records_stay(z):
    body = {"owner": "port:1", "project_id": "p1", "fqdn": "web.example.com", "type": "A", "records": ["10.0.0.5"], "scope": "user"}
    assert z.post("/internal/records", json=body).status_code == 200
    assert load(z, "web A 10.0.0.5\nx A 192.0.2.1\n", replace=True).status_code == 200
    assert set(records(z)) == {("web", "A"), ("x", "A")}
    r = load(z, "web A 10.0.0.6\n")
    assert r.status_code == 400 and "managed" in r.json()["errors"][0]["reason"]


def test_the_quota_counts_the_whole_file(z, quota):
    quota(max_recordsets=3)
    assert load(z, "a A 1.1.1.1\nb A 1.1.1.1\nc A 1.1.1.1\nd A 1.1.1.1\n").status_code == 413
    assert records(z) == {}
    assert load(z, "a A 1.1.1.1\nb A 1.1.1.1\nc A 1.1.1.1\n").status_code == 200
    assert load(z, "d A 1.1.1.1\ne A 1.1.1.1\nf A 1.1.1.1\n", replace=True).status_code == 200


def test_times_outside_the_limits_are_moved_and_said(z):
    r = load(z, "a 5 A 192.0.2.1\nb 4w A 192.0.2.1\n").json()
    assert len(r["notes"]) == 2 and [records(z)[(n, "A")][1] for n in "ab"] == [60, 604800]


def test_what_is_written_can_be_read_again(z):
    load(z, FILE)
    z.put("/zones/example.com/recordsets/quote/TXT", json={"records": ['a "b" \\c; ' + "x" * 600]})
    before, text = records(z), z.get("/zones/example.com/export")
    assert text.headers["content-type"].startswith("text/dns") and " SOA " in text.text and "ns1.cloud.lab." in text.text
    z.delete("/zones/example.com")
    z.post("/zones", json={"name": "example.com"})
    assert load(z, text.text).status_code == 200 and records(z) == before


def test_others_cannot(z):
    z.who["project_id"] = "p2"
    assert load(z, "a A 1.1.1.1\n").status_code == 404 and z.get("/zones/example.com/export").status_code == 404
    assert load(z, "a A 1.1.1.1\n", zone="cloud.lab").status_code == 403
    assert "10.0.0" not in z.get("/zones/internal.cloud.lab/export").text
