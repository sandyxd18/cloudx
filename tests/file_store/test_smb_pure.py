"""What Samba is told about the shares of a network."""
import configparser
import ipaddress

import pytest
from shared import smb_cfg
from shared.nt_hash import nt_hash

N = {"id": "9d33a1f0-0000", "ip": "10.0.0.9"}


def parse(text):
    p = configparser.ConfigParser(delimiters=("=",), interpolation=None)
    p.read_string(text)
    return p


def share(sid="a", *rules):
    return {"id": sid, "path": f"/m/{sid}", "rules": [{"to": t, "level": level} for t, level in rules]}


def render(*shares):
    return smb_cfg.render(N, list(shares), "/st")


@pytest.mark.parametrize("password,digest", [
    ("password", "8846F7EAEE8FB117AD06BDD830B7586C"),
    ("Rahasia-1", "C3803FEFF6DE3F815C5D0D03A37865D3"),   # as openssl has it
    ("x" * 28, None), ("x" * 64, None),   # around the ends of a block of md4
])
def test_the_hash_that_windows_uses(password, digest):
    h = nt_hash(password)
    assert len(h) == 32 and (digest is None or h == digest)


def test_a_share_without_rules_is_not_there():
    """An empty `hosts allow` would let everybody in."""
    assert parse(render(share("a"))).sections() == ["global"]


def test_who_may_write_and_who_may_read():
    p = parse(render(share("a", ("10.0.0.0/30", "rw"), ("10.0.1.0/24", "ro"))))
    assert p["a"]["read only"] == "no" and p["a"]["hosts allow"] == "10.0.0.0/30"
    assert p["a-ro"]["read only"] == "yes" and p["a-ro"]["hosts allow"].split() == ["10.0.0.0/30", "10.0.1.0/24"]
    assert p["a"]["path"] == p["a-ro"]["path"] == "/m/a"
    assert parse(render(share("b", ("10.0.0.5/32", "ro")))).sections() == ["global", "b-ro"]


def test_the_narrowest_rule_counts():
    p = parse(render(share("a", ("10.0.0.0/24", "rw"), ("10.0.0.4/30", "ro"), ("10.0.0.5/32", "rw"))))
    may = [ipaddress.ip_network(x) for x in p["a"]["hosts allow"].split()]
    writes = lambda ip: any(ipaddress.ip_address(ip) in n for n in may)   # noqa: E731
    assert writes("10.0.0.3") and writes("10.0.0.8") and writes("10.0.0.5") and not writes("10.0.0.4") and not writes("10.0.0.6")


def test_only_smb3_encrypted_on_its_own_address():
    g = parse(render())["global"]
    assert g["server min protocol"] == "SMB3_00" and g["smb encrypt"] == "required" and g["map to guest"] == "never"
    assert g["interfaces"] == "10.0.0.9/32" and g["bind interfaces only"] == "yes" and g["smb ports"] == "445" and g["disable netbios"] == "yes"
    assert g["wide links"] == "no" and g["follow symlinks"] == "no"
    assert g["guest account"] != "nobody"   # samba then takes the owner of all files for a guest, and refuses it its own files


def test_everything_it_writes_is_in_the_directory_of_the_network():
    g = parse(render())["global"]
    assert all(g[k].startswith("/st/") for k in ("private dir", "lock directory", "state directory", "cache directory", "pid directory", "ncalrpc dir", "log file", "username map"))


def test_whose_rights_a_change_takes_away():
    old = render(share("a", ("10.0.0.0/24", "rw")), share("b", ("10.0.0.5/32", "ro")))
    peers = {"10.0.0.5", "10.0.0.6"}
    assert smb_cfg.lost(old, old, peers) == set()
    assert smb_cfg.lost(old, render(share("a", ("10.0.0.0/24", "rw"))), peers) == {"10.0.0.5"}
    assert smb_cfg.lost(old, render(share("a", ("10.0.0.0/24", "ro")), share("b", ("10.0.0.5/32", "ro"))), peers) == peers   # no writes any more
    assert smb_cfg.lost(old, render(share("a", ("10.0.0.0/16", "rw")), share("b", ("10.0.0.5/32", "rw"))), peers) == set()   # only more
    assert smb_cfg.lost(old, render(share("a", ("10.0.0.6/32", "rw"))), peers) == {"10.0.0.5"}
