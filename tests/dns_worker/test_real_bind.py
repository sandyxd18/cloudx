"""Signing and copying with the tools of BIND, and a real name server where there is one."""
import os
import shutil
import socket
import subprocess
import time

import dns.dnssec
import dns.name
import dns.query
import dns.rdatatype
import dns.zone
import pytest

from services.dns.app import keys
from services.dns_worker.app import files
from shared.dns_render import render_named_conf

tools = pytest.mark.skipif(not shutil.which("dnssec-signzone") or not shutil.which("named-checkzone"), reason="needs bind9-utils")
server = pytest.mark.skipif(not shutil.which("named") or os.path.exists("/etc/apparmor.d/usr.sbin.named"), reason="needs a named that may read any directory")
SECRET = "c2VjcmV0c2VjcmV0c2VjcmV0c2VjcmV0"
NS = ["ns1.cloud.lab.", "ns2.cloud.lab."]


def job(**kw):
    return {"id": "1", "name": "example.com", "type": "primary", "serial": 1798118162, "of": 1798118162, "ttl": 300, "email": "h@example.com", "valid": 14 * 86400,
            "recordsets": [{"name": "www", "type": "A", "ttl": 60, "records": ["192.0.2.1"]}, {"name": "*.w", "type": "TXT", "ttl": None, "records": ['a "b" ; c']},
                           {"name": "a_b", "type": "A", "ttl": None, "records": ["192.0.2.2"]}, {"name": "sub", "type": "NS", "ttl": None, "records": ["ns.other.org."]}], **kw}


@tools
def test_a_signed_zone_is_right_for_who_checks_it(monkeypatch, tmp_path):
    secret, public = keys.signing_key("example.com")
    monkeypatch.setattr(files.key_client, "fetch_passphrase", lambda i: secret)
    out = files.make(job(key={**public, "secret_id": "s1"}), NS)
    assert "error" not in out and out["serial"] == 1798118162 and secret not in out["content"]
    z = dns.zone.from_text(out["content"], "example.com", relativize=False)
    apex = dns.name.from_text("example.com")
    dnskey = z.get_rdataset(apex, "DNSKEY")
    assert z.get_soa().serial == 1798118162 and [r.to_text() for r in z.get_rdataset(apex, "NS")] == NS
    assert dns.dnssec.make_ds(apex, dnskey[0], "SHA256").to_text() == public["ds"]
    checked = 0
    for name, rds in z.iterate_rdatasets():
        sig = z.get_rdataset(name, "RRSIG", covers=rds.rdtype)
        if rds.rdtype != dns.rdatatype.RRSIG and sig:
            dns.dnssec.validate((name, rds), (name, sig), {apex: dnskey})
            checked += 1
    assert checked >= 8 and not any(rds.rdtype == dns.rdatatype.NSEC for _, rds in z.iterate_rdatasets())   # the names cannot be listed
    f = tmp_path / "z"
    f.write_text(out["content"])
    assert subprocess.run(["named-checkzone", "-k", "ignore", "-i", "local", "example.com", str(f)], capture_output=True).returncode == 0


@tools
def test_a_zone_that_cannot_be_signed_says_why(monkeypatch):
    def away(i):
        raise RuntimeError("key-manager answered 503 for key s1")
    monkeypatch.setattr(files.key_client, "fetch_passphrase", away)
    _, public = keys.signing_key("example.com")
    assert "503" in files.make(job(key={**public, "secret_id": "s1"}), NS)["error"]
    monkeypatch.setattr(files.key_client, "fetch_passphrase", lambda i: "AAAA")
    out = files.make(job(key={**public, "secret_id": "s1"}), NS)
    assert "could not be signed" in out["error"] and "AAAA" not in out["error"]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def named(tmp_path, monkeypatch):
    """Our public name server on a port of its own, with a zone that goes to whoever has the key."""
    root, port = tmp_path / "auth", free_port()
    (root / "zones").mkdir(parents=True)
    (root / "rndc.key").write_text(f'key "rndc-key" {{ algorithm hmac-sha256; secret "{SECRET}"; }};\n')
    body = lambda serial, more="": (f"$ORIGIN example.com.\n$TTL 300\n@ IN SOA ns1.cloud.lab. h.example.com. {serial} 120 60 7200 300\n@ IN NS ns1.cloud.lab.\n"   # noqa: E731
                                    f'www IN A 192.0.2.1\n*.w IN TXT "a \\"b\\" ; c"\na_b IN A 192.0.2.2\n{more}')
    (root / "zones/example.com.zone").write_text(body(7))
    (root / "zones/closed.org.zone").write_text(body(7).replace("example.com", "closed.org"))
    zone = {"scope": "public", "secondaries": []}
    conf = render_named_conf("auth", [{**zone, "name": "example.com", "keyed": [{"address": "192.0.2.77", "name": "cloudx-1", "secret": SECRET}]}, {**zone, "name": "closed.org"}],
                             {"root": str(root), "addresses": ["192.0.2.53"], "check_port": port, "control_port": free_port(), "rate_limit": 20})
    (root / "named.conf").write_text(conf)
    assert subprocess.run(["named-checkconf", str(root / "named.conf")], capture_output=True, text=True).stdout == ""
    p = subprocess.Popen(["named", "-f", "-c", str(root / "named.conf")], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    monkeypatch.setattr(files, "PORT", port)
    monkeypatch.setattr(files.key_client, "fetch_passphrase", lambda i: {"good": SECRET, "bad": SECRET[::-1]}[i])
    for _ in range(50):
        try:
            files._soa("example.com", "127.0.0.1", None)
            break
        except (OSError, files.Failed):
            time.sleep(0.1)
    yield root, body, p
    p.terminate()
    p.wait(10)


def copy(name="example.com", secret="good", key="cloudx-1", **kw):
    return files.make({"id": "2", "name": name, "type": "secondary", "masters": ["127.0.0.1"],
                       "key": {"name": key, "algorithm": "hmac-sha256", "secret_id": secret} if secret else None, **kw}, NS)


@server
def test_a_zone_goes_to_whoever_has_the_key_and_comes_out_the_same(named):
    out = copy()
    assert (out["serial"], out["refresh"], out["expire"]) == (7, 120, 7200), out
    z = dns.zone.from_text(out["content"], relativize=False)
    text = lambda n, t: [r.to_text() for r in z.get_rdataset(dns.name.from_text(f"{n}.example.com"), t)]   # noqa: E731
    assert text("*.w", "TXT") == ['"a \\"b\\" ; c"'] and text("a_b", "A") == ["192.0.2.2"]
    assert copy(have=7) == {"serial": 7, "refresh": 120, "expire": 7200}   # nothing new: no copy
    assert "REFUSED" in copy(secret=None)["error"]
    assert "another secret" in copy(secret="bad")["error"]
    assert "does not know the key" in copy(key="other")["error"]
    assert "closed.org" not in copy(name="closed.org")["error"] and "refuses" in copy(name="closed.org")["error"]
    assert "127.0.0.1" in copy(name="nobody.org")["error"]


@server
def test_a_copy_has_an_end(named, monkeypatch):
    monkeypatch.setattr(files, "MAX_TEXT", 100)
    assert "too big" in copy()["error"]
    monkeypatch.setattr(files, "MAX_RECORDS", 3)
    assert "more than 3 records" in copy()["error"]


def test_a_server_that_is_not_there(monkeypatch):
    monkeypatch.setattr(files, "PORT", free_port())
    assert "cannot be reached" in copy(secret=None)["error"]
