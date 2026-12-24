"""The worker asks the internet whose a zone is, and gives the resolver only the zones that are proven."""
import importlib
from types import SimpleNamespace

import pytest

ID = "0b7c"


@pytest.fixture
def m(monkeypatch):
    m = importlib.import_module("services.dns_worker.app.main")
    monkeypatch.setenv("DNS_UPSTREAM", "192.0.2.1, 192.0.2.2")
    return m


def reply(status="NOERROR", *lines):
    return f";; Got answer:\n;; ->>HEADER<<- opcode: QUERY, status: {status}, id: 1\n;; flags: qr rd ra; QUERY: 1\n\n;; ANSWER SECTION:\n" + "\n".join(lines) + "\n"


def upstream(m, monkeypatch, answers):
    """answers: {(server, type): text or None (no answer)}"""
    calls = []

    def run(cmd, **kw):
        assert cmd[0] == "dig" and kw["check"] is False and kw["timeout"] <= 10
        server, rtype = cmd[-3][1:], cmd[-1]
        calls.append((server, cmd[-2], rtype))
        text = answers.get((server, rtype))
        return SimpleNamespace(returncode=0 if text else 9, stdout=text or "")
    monkeypatch.setattr(m, "run", run)
    return calls


NS = "example.com.\t300\tIN\tNS\tns1.cloud.lab."
TXT = f'_cloudx.example.com. 300 IN TXT "cloudx-zone={ID}"'
Z = {"id": ID, "name": "example.com", "name_server": "ns1.cloud.lab", "txt_name": "_cloudx.example.com", "txt_value": f"cloudx-zone={ID}"}


def test_the_domain_points_to_us(m, monkeypatch):
    calls = upstream(m, monkeypatch, {("192.0.2.1", "NS"): reply("NOERROR", "example.com. 300 IN NS ns.other.org.", NS.upper())})
    assert m.find_proof(Z) == "delegated" and calls == [("192.0.2.1", "example.com.", "NS")]


def test_the_owner_wrote_our_text(m, monkeypatch):
    calls = upstream(m, monkeypatch, {("192.0.2.1", "NS"): reply("NOERROR", "example.com. 300 IN NS ns.other.org."), ("192.0.2.1", "TXT"): reply("NOERROR", '_cloudx.example.com. 300 IN TXT "x"', TXT)})
    assert m.find_proof(Z) == "txt" and calls[-1] == ("192.0.2.1", "_cloudx.example.com.", "TXT")


@pytest.mark.parametrize("txt", ['"cloudx-zone=other"', f'"cloudx-zone={ID}0"', f'"a" "cloudx-zone={ID}"'])
def test_another_text_is_no_proof(m, monkeypatch, txt):
    upstream(m, monkeypatch, {("192.0.2.1", "NS"): reply("NXDOMAIN"), ("192.0.2.1", "TXT"): reply("NOERROR", f"_cloudx.example.com. 300 IN TXT {txt}")})
    assert m.find_proof(Z) == "none"


def test_a_name_server_that_only_looks_like_ours(m, monkeypatch):
    upstream(m, monkeypatch, {("192.0.2.1", "NS"): reply("NOERROR", "example.com. 300 IN NS ns1.cloud.lab.evil.org.", "ns1.cloud.lab. 300 IN A 192.0.2.9"), ("192.0.2.1", "TXT"): reply("NXDOMAIN")})
    assert m.find_proof(Z) == "none"


def test_no_answer_is_not_a_no(m, monkeypatch):
    upstream(m, monkeypatch, {})
    assert m.find_proof(Z) == "unknown"
    upstream(m, monkeypatch, {("192.0.2.1", "NS"): reply("SERVFAIL"), ("192.0.2.2", "NS"): reply("SERVFAIL"), ("192.0.2.1", "TXT"): reply("NXDOMAIN")})
    assert m.find_proof(Z) == "unknown"
    monkeypatch.setenv("DNS_UPSTREAM", "")
    assert m.find_proof(Z) == "unknown"


def test_the_next_server_is_asked_when_one_does_not_answer(m, monkeypatch):
    upstream(m, monkeypatch, {("192.0.2.2", "NS"): reply("NOERROR", NS)})
    assert m.find_proof(Z) == "delegated"


def test_a_round_reports_each_zone(m, monkeypatch):
    posts = []
    monkeypatch.setattr(m.catalog, "url", lambda s: "http://dns/")
    monkeypatch.setattr(m.requests, "get", lambda url, **k: SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"zones": [Z, {**Z, "id": "2"}]}))
    monkeypatch.setattr(m.requests, "post", lambda url, json, **k: posts.append((url, json)))
    found = iter(["txt", "none"])
    monkeypatch.setattr(m, "find_proof", lambda z: next(found))
    m.check_proofs()
    assert posts == [(f"http://dns/internal/zones/{ID}/proof", {"found": "txt"}), ("http://dns/internal/zones/2/proof", {"found": "none"})]


def test_the_resolver_gets_only_what_is_proven(m, monkeypatch, tmp_path):
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m.shutil, "chown", lambda *a: None)
    monkeypatch.setattr(m, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    for role in ("auth", "resolver"):
        (tmp_path / role).mkdir()
        (tmp_path / role / "rndc.key").write_text("k")

    def z(name, scope="public", **kw):
        return {"id": name, "name": name, "scope": scope, "email": "a@b.c", "ttl": 300, "serial": 1, "recordsets": [], "secondaries": [], **kw}
    state = {"base": "cloud.lab", "zones": [z("cloud.lab", trusted=True), z("no.org", trusted=False), z("no.net", "internal", trusted=False), z("yes.org", trusted=True), z("old.api")]}
    m.sync("auth", state)
    assert {f.stem for f in (tmp_path / "auth/zones").glob("*")} == {"cloud.lab", "no.org", "yes.org", "old.api"}
    m.sync("resolver", state)
    assert {f.stem for f in (tmp_path / "resolver/zones").glob("*")} == {"cloud.lab", "yes.org", "old.api"}   # an API of before says nothing about it
    assert "no.org" not in (tmp_path / "resolver/named.conf").read_text()
