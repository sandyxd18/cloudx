import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "cli"))

from click.testing import CliRunner  # noqa: E402

from cloudx_cli.commands import dns as dnscmd  # noqa: E402
from cloudx_cli.main import cli  # noqa: E402


def run(monkeypatch, args, reply=None):
    calls = []

    def fake(method, url, profile="default", **kw):
        calls.append((method, url.replace(dnscmd.DEFAULT_URLS["dns"], ""), kw.get("json")))
        return reply(method, url) if reply else {"zones": [], "recordsets": [], "secondaries": []}
    monkeypatch.setattr(dnscmd, "_api", fake)
    res = CliRunner().invoke(cli, ["-o", "json", "dns", *args])
    assert res.exit_code == 0, res.output
    return calls, res.output


def test_calls(monkeypatch):
    assert run(monkeypatch, ["zone", "create", "example.com", "--internal"])[0] == [
        ("post", "/zones", {"name": "example.com", "ttl": 300, "scope": "internal"})]
    assert run(monkeypatch, ["record", "create", "example.com", "www", "A", "1.2.3.4"])[0] == [
        ("post", "/zones/example.com/recordsets", {"name": "www", "type": "A", "records": ["1.2.3.4"]})]
    assert run(monkeypatch, ["record", "set", "z", "r1", "9.9.9.9", "--ttl", "60"])[0][0][0] == "put"
    assert run(monkeypatch, ["record", "delete", "z", "r1"])[0][0][:2] == ("delete", "/zones/z/recordsets/r1")
    assert run(monkeypatch, ["secondary", "add", "z", "203.0.113.5"])[0][0][2] == {"address": "203.0.113.5"}
    assert run(monkeypatch, ["secondary", "remove", "z", "s1"])[0][0][:2] == ("delete", "/zones/z/secondaries/s1")


def test_zone_show_prints_the_platform_name_server(monkeypatch):
    def reply(method, url):
        if url.endswith("/zones"):
            return {"zones": [{"name": "elb.cloud.lab", "kind": "platform"}, {"name": "cloud.lab", "kind": "platform"}]}
        return {"name": "example.com", "kind": "user", "scope": "public"}
    assert "NS: ns1.cloud.lab" in run(monkeypatch, ["zone", "show", "example.com"], reply)[1]


UNPROVEN = {"name": "corp.example.com", "kind": "user", "scope": "internal", "proof": None,
            "verification": {"txt_name": "_cloudx.corp.example.com", "txt_value": "cloudx-zone=z1"}}


def test_a_zone_without_proof_says_what_to_do(monkeypatch):
    def reply(method, url):
        return {"zones": [{"name": "cloud.lab", "kind": "platform"}]} if method == "get" and url.endswith("/zones") else {**UNPROVEN}
    out = run(monkeypatch, ["zone", "show", "corp.example.com"], reply)[1]
    assert '_cloudx.corp.example.com TXT "cloudx-zone=z1"' in out and "NS:" not in out
    assert "_cloudx" in run(monkeypatch, ["zone", "create", "corp.example.com", "--internal"], reply)[1]


def test_verify_trust_and_the_list_by_proof(monkeypatch):
    def reply(method, url):
        return {"zones": []} if "/zones?" in url else {**UNPROVEN, "proof": "admin"}
    assert run(monkeypatch, ["zone", "verify", "z"], reply)[0][0][:2] == ("post", "/zones/z/verify")
    assert run(monkeypatch, ["zone", "trust", "z"], reply)[0][0] == ("patch", "/zones/z", {"trusted": True})
    assert run(monkeypatch, ["zone", "trust", "z", "--off"], reply)[0][0] == ("patch", "/zones/z", {"trusted": False})
    assert run(monkeypatch, ["zone", "list", "--proof", "legacy"], reply)[0][0][1] == "/zones?proof=legacy"


def test_records_by_name_and_type(monkeypatch):
    call = lambda *a: run(monkeypatch, ["record", *a], lambda m, u: {})[0][0]   # noqa: E731
    assert call("set", "z", "@", "mx", "10 mail.x.org", "20 b.x.org", "--ttl", "0") == ("put", "/zones/z/recordsets/%40/MX", {"records": ["10 mail.x.org", "20 b.x.org"], "ttl": None})
    assert call("set", "z", "www", "A", "1.1.1.1", "--description", "") == ("put", "/zones/z/recordsets/www/A", {"records": ["1.1.1.1"], "description": None})
    assert call("set", "z", "r1", "9.9.9.9") == ("put", "/zones/z/recordsets/r1", {"records": ["9.9.9.9"]})
    assert call("delete", "z", "*.a", "txt")[1] == "/zones/z/recordsets/%2A.a/TXT"
    found = lambda m, u: {"recordsets": [{"zone_name": "z", "name": "www", "type": "A", "ttl": None, "records": ["1.1.1.1"]}], "truncated": True}   # noqa: E731
    calls, out = run(monkeypatch, ["record", "search", "a b", "--type", "A"], found)
    assert calls[0][1] == "/recordsets?q=a+b&type=A" and "There are more" in out


def test_files_transfers_and_blacklist(monkeypatch, tmp_path):
    f = tmp_path / "zone"
    f.write_text("www A 1.1.1.1\n")
    done = lambda m, u: {"created": 1, "ignored": [{"line": 3, "reason": "SOA"}], "notes": ["line 4: TTL"]} if u.endswith("/import") else {"name": "x.org"}   # noqa: E731
    calls, out = run(monkeypatch, ["zone", "import", "x.org", str(f), "--replace", "--create"], done)
    assert calls == [("post", "/zones", {"name": "x.org"}), ("post", "/zones/x.org/import", {"zone_file": "www A 1.1.1.1\n", "replace": True})]
    assert "line 3 left out: SOA" in out and "line 4: TTL" in out
    assert "$TTL 300\n" in run(monkeypatch, ["zone", "export", "x.org"], lambda m, u: "$TTL 300\n")[1]
    calls, out = run(monkeypatch, ["transfer", "create", "x.org", "--to", "p2"], lambda m, u: {"id": "t1", "key": "k1"})
    assert calls == [("post", "/zones/x.org/transfers", {"project_id": "p2"})] and "transfer accept t1 k1" in out
    assert run(monkeypatch, ["transfer", "accept", "t1", "k1"], lambda m, u: {"name": "x"})[0] == [("post", "/transfers/t1/accept", {"key": "k1"})]
    calls, _ = run(monkeypatch, ["blacklist", "remove", "co.id"], lambda m, u: {"blacklists": [{"id": "b1", "pattern": "co.id"}]})
    assert calls[-1][:2] == ("delete", "/blacklists/b1")
