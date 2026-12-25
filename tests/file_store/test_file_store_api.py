"""Share networks, shares and access rules: what the API keeps, and what it hands to the worker."""
import pytest

from tests.file_store.conftest import activate, mk_net


@pytest.mark.parametrize("network,switch", [({"ovn_name": "net-1111"}, "net-1111"), ({}, "private-net")])
def test_a_share_network_records_the_logical_switch_of_its_network(fs, network, switch):
    # an older networking-api shows no ovn_name: its switches are named as the network
    fs.network.update(network)
    made = mk_net(fs)

    with fs.m.SessionLocal() as db:
        assert db.get(fs.m.ShareNetwork, made["id"]).switch == switch


def test_the_agent_binds_the_logical_port_of_a_share_network(fs):
    mk_net(fs)

    assert fs.get("/internal/fs-agent/node1").json()["share_networks"][0]["port_name"] == "port-1111"


def test_flow_create_access_extend_delete(fs):
    sn = mk_net(fs)
    assert sn["status"] == "creating" and sn["ip"] == "10.0.0.50"
    assert fs.post("/shares", json={"name": "s", "size_gb": 1, "share_network_id": sn["id"]}).status_code == 409
    activate(fs, sn["id"])
    sh = fs.post("/shares", json={"name": "s", "size_gb": 1, "share_network_id": sn["id"]})
    assert sh.status_code == 201 and sh.json()["export_location"] == f"10.0.0.50:/{sh.json()['id']}"
    sid = sh.json()["id"]
    assert fs.post("/shares", json={"name": "s", "size_gb": 1, "share_network_id": sn["id"]}).status_code == 409
    agent = fs.get("/internal/fs-agent/node1").json()
    assert agent["shares"][0]["status"] == "creating" and agent["shares"][0]["rules"] == []
    fs.post("/internal/fs-agent/node1/report", json={"shares": {sid: "available"}})
    assert fs.post(f"/shares/{sid}/extend", json={"size_gb": 1}).status_code == 409
    assert fs.post(f"/shares/{sid}/extend", json={"size_gb": 3}).json()["status"] == "extending"
    assert fs.delete(f"/share-networks/{sn['id']}").status_code == 409
    assert fs.delete(f"/shares/{sid}").status_code == 202
    fs.post("/internal/fs-agent/node1/report", json={"shares": {sid: "deleted"}})
    assert fs.get(f"/shares/{sid}").status_code == 404
    assert fs.delete(f"/share-networks/{sn['id']}").status_code == 202
    fs.post("/internal/fs-agent/node1/report", json={"share_networks": {sn["id"]: "deleted"}})
    assert fs.get(f"/share-networks/{sn['id']}").status_code == 404
    assert ("DELETE", "/ports/port1") in fs.calls


def test_access_rules(fs):
    sn = mk_net(fs)
    activate(fs, sn["id"])
    sid = fs.post("/shares", json={"name": "s", "size_gb": 1, "share_network_id": sn["id"]}).json()["id"]
    p = f"/shares/{sid}/access"
    for bad in ({"to": "0.0.0.0/0", "level": "rw"}, {"to": "10.0.0.0/7", "level": "rw"}, {"to": "x", "level": "rw"},
                {"to": "10.0.0.5", "level": "root"}):
        assert fs.post(p, json=bad).status_code == 422
    r = fs.post(p, json={"to": "10.0.0.5", "level": "ro"})
    assert r.status_code == 201 and r.json()["to"] == "10.0.0.5/32"
    assert fs.post(p, json={"to": "10.0.0.5/32", "level": "rw"}).status_code == 409
    assert fs.get("/internal/fs-agent/node1").json()["shares"][0]["rules"] == [{"to": "10.0.0.5/32", "level": "ro"}]
    assert fs.delete(f"{p}/{r.json()['id']}").status_code == 204
    assert fs.get(p).json()["items"] == []


def test_other_project_cannot_see(fs):
    sn = mk_net(fs)
    activate(fs, sn["id"])
    sid = fs.post("/shares", json={"name": "s", "size_gb": 1, "share_network_id": sn["id"]}).json()["id"]
    fs.who.update(project_id="p2")
    assert fs.get(f"/shares/{sid}").status_code == 404
    assert fs.get("/shares").json()["items"] == []
    assert fs.post(f"/shares/{sid}/access", json={"to": "10.0.0.5", "level": "rw"}).status_code == 404


def test_ready_at_is_set_once_and_stale_errors_list_only_never_ready(fs):
    from datetime import datetime, timedelta
    m = fs.m
    sn = mk_net(fs)
    activate(fs, sn["id"])
    sh = fs.post("/shares", json={"name": "ok", "size_gb": 1, "share_network_id": sn["id"]}).json()
    fs.post("/internal/fs-agent/node1/report", json={"shares": {sh["id"]: "available"}})
    bad = fs.post("/shares", json={"name": "bad", "size_gb": 1, "share_network_id": sn["id"]}).json()
    fs.post("/internal/fs-agent/node1/report", json={"shares": {bad["id"]: "error"}})
    old = datetime.utcnow() - timedelta(hours=30)
    with m.SessionLocal() as s:
        assert s.get(m.Share, sh["id"]).ready_at is not None
        assert s.get(m.ShareNetwork, sn["id"]).ready_at is not None
        for row in (s.get(m.Share, sh["id"]), s.get(m.Share, bad["id"])):
            row.created_at = old
        s.get(m.Share, sh["id"]).status = "error"   # was ready once, then broke: not reaped
        s.commit()
    items = fs.get("/internal/stale-errors?hours=24").json()["items"]
    assert items == [{"id": bad["id"], "kind": "share"}]
    assert fs.get("/internal/stale-errors?hours=48").json()["items"] == []
