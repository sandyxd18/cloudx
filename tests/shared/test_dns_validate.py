import pytest

from shared.dns_validate import check_record, normalize_name, normalize_zone_name, problems


def test_zone_name_is_normalized_and_validated():
    assert normalize_zone_name("Example.COM.") == "example.com"
    for bad in ("", "com", "-a.com", "a..com", "a_b.com", "x" * 64 + ".com", "a b.com", "a.com\nb"):
        with pytest.raises(ValueError):
            normalize_zone_name(bad)


def test_record_name_is_relative():
    assert normalize_name("WWW") == "www"
    assert normalize_name("@") == "@"
    assert normalize_name("*.api") == "*.api"
    assert normalize_name("_sip._tcp") == "_sip._tcp"
    for bad in ("www.", "a b", "a..b", "-x", "", "w\nww", "a\n@ IN A 1.1.1.1"):
        with pytest.raises(ValueError):
            normalize_name(bad)


def test_record_data_per_type():
    assert check_record("A", "www", ["1.2.3.4", "1.2.3.4"]) == ["1.2.3.4"]
    assert check_record("AAAA", "www", ["2001:DB8::1"]) == ["2001:db8::1"]
    assert check_record("CNAME", "www", ["Target.Example.com"]) == ["target.example.com."]
    assert check_record("MX", "@", ["10 Mail.example.com."]) == ["10 mail.example.com."]
    assert check_record("SRV", "_sip._tcp", ["1 2 5060 sip.example.com"]) == ["1 2 5060 sip.example.com."]
    assert check_record("NS", "sub", ["ns1.example.com"]) == ["ns1.example.com."]
    assert check_record("PTR", "4", ["host.example.com"]) == ["host.example.com."]
    for rtype, data in (("A", "999.1.1.1"), ("A", "::1"), ("AAAA", "1.2.3.4"), ("MX", "x mail.example.com"),
                        ("MX", "70000 mail.example.com"), ("SRV", "1 2 3"), ("CNAME", "a b"),
                        ("TXT", "line1\nline2"), ("TXT", "tab\there"), ("TXT", "caf\u00e9"), ("MX", "10 a.com\n@ IN A 1.1.1.1")):
        with pytest.raises(ValueError):
            check_record(rtype, "x", [data])
    with pytest.raises(ValueError):
        check_record("CNAME", "x", ["a.com", "b.com"])
    with pytest.raises(ValueError):
        check_record("A", "x", [])
    with pytest.raises(ValueError):
        check_record("SOA", "x", ["whatever"])


def test_txt_keeps_quotes_semicolons_and_backslashes_verbatim():
    raw = 'v=spf1 "quoted" ; back\\slash'
    assert check_record("TXT", "@", [raw]) == [raw]


def test_records_that_do_not_go_together():
    a = ["192.0.2.1"]
    assert problems("example.com", {("www", "CNAME"): ["x.net."], ("www2", "A"): a, ("www2", "AAAA"): ["::1"]}) == []
    for sets in ({("@", "CNAME"): ["x.net."]}, {("www", "A"): a, ("www", "CNAME"): ["x.net."]}, {("x", "DS"): ["1 13 2 ab"]},
                 {("@", "NS"): ["ns.example.com."]}, {("@", "NS"): ["example.com."]}, {("@", "NS"): ["ns1.cloud.lab."]}, {("a" * 250, "A"): a}):
        assert len(problems("example.com", sets, ("ns1.cloud.lab.",))) == 1, sets
    assert problems("example.com", {("@", "NS"): ["ns.example.com.", "ns.other.net."], ("ns", "AAAA"): ["::1"]}, ("ns1.cloud.lab.",)) == []


def test_a_value_is_never_cut_at_a_semicolon():
    """The library takes what follows as a comment."""
    with pytest.raises(ValueError, match="quotes"):
        check_record("CAA", "@", ["0 issue letsencrypt.org; accounturi=https://a.example/1"])
    assert check_record("CAA", "@", ['0 issue "letsencrypt.org; accounturi=https://a.example/1"']) == ['0 issue "letsencrypt.org; accounturi=https://a.example/1"']
    assert check_record("HTTPS", "@", ['1 . alpn="h2"']) == ['1 . alpn="h2"']
