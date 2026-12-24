"""The port of a share network: its security group follows the access rules, and it is released."""
import pytest
import requests
from shared.auth_middleware import require_auth, require_internal
from fastapi.testclient import TestClient

from tests.file_store.conftest import mk_net, mk_share, report
from tests.networking_peer import OTHER, net_ports, networking_peer
from tests.stack import fresh_service

DOWN = requests.ConnectionError("down")


def allow(fs, to, share="s"):
    r = fs.post(f"/shares/{share}/access", json={"to": to})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_the_port_lets_in_who_may_mount_a_share_of_the_network(fs):
    mk_share(fs)
    mk_share(fs, "t")
    assert fs.ingress == [] and ("PUT", "/internal/ports/port1/ingress") in fs.calls   # closed from the start
    one = allow(fs, "10.0.0.5")
    allow(fs, "10.0.0.0/25", "t")
    assert fs.ingress == ["10.0.0.0/25"]   # it holds the other one
    allow(fs, "10.0.0.200", "t")
    assert fs.ingress == ["10.0.0.0/25", "10.0.0.200/32"]
    fs.delete(f"/shares/s/access/{one}")
    fs.delete("/shares/t/access/10.0.0.0/25")
    assert fs.ingress == ["10.0.0.200/32"]


def test_rules_that_networking_did_not_take_are_sent_again(fs):
    mk_share(fs)
    fs.broken["ingress"] = DOWN
    allow(fs, "10.0.0.5")   # the rule is kept
    sn = fs.get("/share-networks/sn").json()
    assert fs.ingress == [] and "not all in force" in sn["status_reason"] and sn["status"] == "active"
    fs.broken.clear()
    fs.get("/internal/fs-agent/node1")
    assert fs.ingress == ["10.0.0.5/32"] and fs.get("/share-networks/sn").json()["status_reason"] is None
    n = len(fs.calls)
    fs.get("/internal/fs-agent/node1")
    assert len(fs.calls) == n   # nothing is new


def test_the_rules_of_a_deleted_share_go_with_it(fs):
    s = mk_share(fs)
    allow(fs, "10.0.0.5")
    fs.delete("/shares/s")
    report(fs, shares={s["id"]: "deleted"})
    fs.get("/internal/fs-agent/node1")
    assert fs.ingress == []


def test_a_port_that_stays_is_released_later(fs):
    sn = mk_net(fs)
    fs.delete("/share-networks/sn")
    fs.broken["DELETE /ports"] = DOWN
    report(fs, share_networks={sn["id"]: "deleted"})
    left = fs.get(f"/share-networks/{sn['id']}").json()
    assert left["status"] == "deleting" and "port is not released" in left["status_reason"]

    gone = requests.HTTPError("404", response=type("R", (), {"status_code": 404}))
    fs.broken["DELETE /ports"] = gone   # it went, the answer did not arrive
    report(fs, share_networks={sn["id"]: "deleted"})
    assert fs.get(f"/share-networks/{sn['id']}").status_code == 404


def test_a_share_network_that_could_not_be_closed_is_not_made(fs):
    fs.broken["ingress"] = DOWN
    assert fs.post("/share-networks", json={"name": "sn", "network_id": "n1"}).status_code == 502
    assert ("DELETE", "/ports/port1") in fs.calls and fs.get("/share-networks").json()["items"] == []


def test_a_share_has_a_limited_number_of_rules(fs):
    mk_share(fs)
    fs.m.access_rules.MAX_RULES = 2
    allow(fs, "10.0.0.5"), allow(fs, "10.0.0.6")
    assert fs.post("/shares/s/access", json={"to": "10.0.0.7"}).status_code == 409


# --- with the real networking

@pytest.fixture
def both(monkeypatch, tmp_path):
    monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")
    monkeypatch.setenv("FILE_STORE_HOST", "node1")
    net, _ = networking_peer(monkeypatch, tmp_path)
    m = fresh_service("file_store", monkeypatch, tmp_path)
    m.main.app.dependency_overrides[require_auth] = lambda: dict(OTHER)
    m.main.app.dependency_overrides[require_internal] = lambda: None
    monkeypatch.setattr(m.access, "publish_event", lambda *a: None)
    net.app.dependency_overrides[require_auth] = lambda: dict(OTHER)
    c = TestClient(m.main.app)
    c.net, c.api, c.m_session, c.models = net, TestClient(net.app), m.SessionLocal, m.models
    c.sn = c.post("/share-networks", json={"name": "sn", "network_id": "net-p2"}).json()
    return c


def group(c):
    [port] = net_ports(c.net).values()
    [g] = [g for g in c.api.get("/security-groups").json()["items"] if g["name"] == f"fs-{port.id}"]
    assert g["id"] in port.security_group_ids and "sg-default" not in port.security_group_ids
    return c.api.get(f"/security-groups/{g['id']}").json()


def test_the_owner_sees_the_group_and_cannot_change_it(both):
    g = group(both)
    assert g["managed_by"] == "file-store" and g["security_group_rules"] == []
    r = both.api.post(f"/security-groups/{g['id']}/rules", json={"direction": "ingress", "protocol": "tcp", "port_range_min": 2049, "port_range_max": 2049})
    assert r.status_code == 409 and "access rules" in r.json()["detail"]


def test_a_rule_opens_nfs_for_its_address_only(both):
    mk_share(both)
    allow(both, "10.3.0.7")
    assert [(r["direction"], r["protocol"], r["port_range_min"], r["port_range_max"], r["remote_ip_prefix"]) for r in group(both)["security_group_rules"]] == [
        ("ingress", "tcp", 2049, 2049, "10.3.0.7/32")]


def test_the_group_goes_with_the_port(both):
    both.delete("/share-networks/sn")
    report(both, share_networks={both.sn["id"]: "deleted"})
    assert not net_ports(both.net) and not [g for g in both.api.get("/security-groups").json()["items"] if g["name"].startswith("fs-")]


def test_a_port_of_before_leaves_the_default_group_and_keeps_the_others(both):
    group(both)
    with both.net.db.SessionLocal() as db:   # as 1.0 made it
        m = both.net.models
        port = db.query(m.Port).one()
        port.security_group_ids = "sg-default,sg-p2"
        db.query(m.SecurityGroup).filter_by(name=f"fs-{port.id}").delete()
        db.commit()
    with both.m_session() as db:
        db.query(both.models.ShareNetwork).update({"ingress": None})
        db.commit()
    both.get("/internal/fs-agent/node1")
    group(both)
    [port] = net_ports(both.net).values()
    assert "sg-p2" in port.security_group_ids
