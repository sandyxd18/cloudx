"""What the worker tells about each zone: what BIND answers with, not what was written."""
import subprocess
from types import SimpleNamespace

import pytest

from tests.dns_worker.test_dns_worker_catalog import worker


class Bind:
    """rndc, named-checkzone and the answers of both name servers, over the files that the worker writes."""

    def __init__(self, m, root, monkeypatch):
        self.m, self.root, self.reloads, self.broken, self.refused, self.loaded = m, root, 0, False, {}, {}
        monkeypatch.setattr(m, "ROOT", root)
        monkeypatch.setattr(m, "run", self.run)
        monkeypatch.setattr(m, "ask_serial", lambda role, name: self.loaded[role].get(name, 0) if role in self.loaded else None)
        monkeypatch.setattr(m.shutil, "chown", lambda *a: None)
        monkeypatch.setattr(m.time, "sleep", lambda s: None)

    def run(self, cmd, check=True, timeout=None, **kw):
        out, code = "", 0
        if cmd[0] == "named-checkzone":
            why = self.refused.get(cmd[-2])
            out, code = (f"zone {cmd[-2]}/IN: {why}\nzone {cmd[-2]}/IN: not loaded due to errors.\n", 1) if why else ("OK\n", 0)
        elif cmd[-1] == "reload" or cmd[:2] == ["systemctl", "restart"]:
            self.reloads += cmd[-1] == "reload"
            code = int(self.broken)
            if not self.broken:
                role = "auth" if "auth" in " ".join(cmd) else "resolver"
                self.loaded[role] = {f.stem: int(f.read_text().split(" SOA ")[1].split()[2]) for f in (self.root / role / "zones").glob("*.zone")
                                     if f'zone "{f.stem}"' in (self.root / role / "named.conf").read_text()}
        return subprocess.CompletedProcess(cmd, code, out, "")


@pytest.fixture
def bind(monkeypatch, tmp_path):
    m = worker()
    for role in ("auth", "resolver"):
        (tmp_path / role).mkdir()
        (tmp_path / role / "rndc.key").write_text("k")
    b = Bind(m, tmp_path, monkeypatch)
    b.zones, b.sent = [], []
    monkeypatch.setattr(m.catalog, "url", lambda s, interface="internal": "http://d")
    monkeypatch.setattr(m.requests, "get", lambda url, **kw: SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"base": "cloud.lab", "zones": b.zones}))
    monkeypatch.setattr(m.requests, "post", lambda url, **kw: b.sent.append((url, kw["json"])) or SimpleNamespace(raise_for_status=lambda: None))
    b.worker = m.Worker()

    def tick():
        b.worker.tick()
        return {zid: (z["serial"], z["error"]) for zid, z in b.sent[-1][1]["zones"].items()}
    b.tick = tick
    return b


def zone(name="example.com", serial=5, scope="public", trusted=True):
    return {"id": name, "name": name, "serial": serial, "scope": scope, "trusted": trusted, "ttl": 300, "email": "h@example.com", "secondaries": [],
            "recordsets": [{"name": "www", "type": "A", "ttl": None, "records": ["192.0.2.1"]}]}


def test_the_served_version_is_reported_with_the_host(bind):
    bind.zones = [zone()]
    assert bind.tick() == {"example.com": (5, None)}
    url, body = bind.sent[-1]
    assert url == "http://d/internal/served" and body["host"]
    assert bind.reloads == 2 and bind.tick() == {"example.com": (5, None)} and bind.reloads == 2   # nothing new: nothing loaded


def test_a_reload_that_fails_is_told_and_done_again(bind):
    bind.zones = [zone()]
    bind.tick()
    bind.zones, bind.broken = [zone(serial=6)], True
    serial, error = bind.tick()["example.com"]
    assert serial == 5 and "name server" in error
    assert bind.tick()["example.com"][1]   # still, although the file did not change
    bind.broken = False
    assert bind.tick() == {"example.com": (6, None)}


def test_a_zone_that_bind_refuses_keeps_its_old_version_and_says_why(bind):
    bind.zones = [zone(), zone("other.org")]
    bind.tick()
    bind.zones, bind.refused = [zone(serial=6), zone("other.org", serial=7)], {"example.com": "NS 'x' has no address records"}
    out = bind.tick()
    assert out["example.com"] == (5, "NS 'x' has no address records") and out["other.org"] == (7, None)
    n = bind.reloads
    bind.tick()
    assert bind.reloads == n   # nothing to load again for it
    bind.refused = {}
    assert bind.tick()["example.com"] == (6, None)


def test_a_zone_that_nobody_serves_is_no_version(bind):
    bind.zones = [zone("corp.example.com", scope="internal", trusted=False), zone("priv.internal", scope="internal"), zone("un.example", trusted=False)]
    assert bind.tick() == {"corp.example.com": (0, None), "priv.internal": (5, None), "un.example": (5, None)}
    assert {f.stem for f in (bind.root / "auth/zones").glob("*")} == {"un.example"} and {f.stem for f in (bind.root / "resolver/zones").glob("*")} == {"priv.internal"}


def test_a_name_server_that_lost_its_zones_gets_them_again(bind):
    bind.zones = [zone()]
    bind.tick()
    bind.loaded["resolver"] = {}
    bind.worker.checked = 0   # the regular look at all zones
    bind.tick()
    assert bind.loaded["resolver"] == {"example.com": 5} and bind.sent[-1][1]["zones"]["example.com"]["serial"] == 5


def test_a_name_server_that_stopped_is_seen_in_the_next_round(bind):
    bind.zones = [zone(), zone("other.org")]
    bind.tick()
    del bind.loaded["resolver"]
    bind.broken = True
    assert all(serial == 0 and "name server" in error for serial, error in bind.tick().values())
    bind.broken = False
    assert bind.tick() == {"example.com": (5, None), "other.org": (5, None)}


def test_a_configuration_that_is_refused_does_not_replace_the_old_one(bind, monkeypatch):
    bind.zones = [zone()]
    bind.tick()
    conf = (bind.root / "auth/named.conf").read_text()
    inner = bind.run
    monkeypatch.setattr(bind.m, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "unknown option", "") if cmd[0] == "named-checkconf" else inner(cmd, **kw))
    bind.zones = [zone(), zone("new.org")]
    assert "unknown option" in bind.tick()["new.org"][1] and (bind.root / "auth/named.conf").read_text() == conf


def test_names_of_projects():
    m = worker()
    names = {"bbbbbb22": "team-a", "aaaaaa11": "Team A", "cccccc33": "Other", "dddddd44": "x" * 60, "eeeeee55": "x" * 50}   # the oldest first
    assert m.project_labels(names) == {"bbbbbb22": "team-a", "aaaaaa11": "team-a-aaaaaa", "cccccc33": "other", "dddddd44": "x" * 40, "eeeeee55": "x" * 33 + "-eeeeee"}


def test_names_of_floating_ips_backwards(monkeypatch):
    m = worker()
    f = [{"id": "1", "project_id": "p", "floating_ip_address": "192.0.2.9", "ptr": "mail.example.com"}, {"id": "2", "project_id": "p", "floating_ip_address": "192.0.2.10", "ptr": None},
         {"id": "3", "project_id": "p", "floating_ip_address": "198.51.100.1", "ptr": "x.example.com"}]
    want = [r for x in f for r in m.dns_names.fip_records(x, "cloud.lab", ["2.0.192.in-addr.arpa"])]
    assert [(r["owner"], r["fqdn"], r["type"], r["records"], r["scope"]) for r in want if r["type"] == "PTR"] == [
        ("floating_ip_ptr:1", "9.2.0.192.in-addr.arpa", "PTR", ["mail.example.com."], "reverse"),
        ("floating_ip_ptr:2", "10.2.0.192.in-addr.arpa", "PTR", ["192-0-2-10.compute.cloud.lab."], "reverse")]
    assert len([r for r in want if r["type"] == "A"]) == 3
