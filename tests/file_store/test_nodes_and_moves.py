"""Several file store nodes: where a share network goes, and what becomes of it when its node is silent or has to be empty."""
from datetime import datetime, timedelta

import pytest

from tests.file_store.conftest import activate, mk_net, mk_share, mk_snap


def seen(c, host, ago=0, up=3600, types=("lvm", "ceph"), room=50, chassis=None, protocols=("nfs",)):
    """A node that was heard `ago` seconds ago, and without a break for `up` seconds before that."""
    at = datetime.utcnow() - timedelta(seconds=ago)
    r = c.post(f"/internal/fs-agent/{host}/alive", json={"chassis": chassis or f"ch-{host}", "room": {t: room for t in types}, "protocols": list(protocols)})
    assert r.status_code == 200, r.text
    with c.m.SessionLocal() as db:
        n = db.get(c.m.Node, host)
        n.last_seen, n.up_since = at, at - timedelta(seconds=up)
        db.commit()


def admin(c):
    c.who.update(role="admin")


def rounds(c):
    c.m.nodes.round_()


def net_of(c, nid):
    return c.get(f"/share-networks/{nid}").json()


def work_of(c, host):
    return {n["id"]: n for n in c.get(f"/internal/fs-agent/{host}").json()["share_networks"]}


def say(c, host, **rows):
    r = c.post(f"/internal/fs-agent/{host}/report", json=rows)
    assert r.status_code == 200, r.text


def two_nodes(c, kind="ceph"):
    """A network of node1, which is active, and node2, which could take it."""
    seen(c, "node1", room=60)
    n = c.post("/share-networks", json={"name": "sn", "network_id": "n1", "share_type": kind}).json()
    assert n["host"] == "node1"
    seen(c, "node2")
    activate(c, n["id"])
    c.calls.clear()
    return n["id"]


# --- types and places

def test_a_new_share_network_goes_to_the_node_with_the_most_room(fs):
    seen(fs, "node1", room=10)
    seen(fs, "node2", room=40)
    seen(fs, "node3", room=900, ago=120)          # silent
    seen(fs, "node4", room=900, types=("ceph",))
    n = mk_net(fs)
    assert (n["host"], n["share_type"]) == ("node2", "lvm")


def test_ceph_has_the_same_room_everywhere_so_the_networks_are_spread(fs):
    seen(fs, "node1"), seen(fs, "node2")
    made = [fs.post("/share-networks", json={"name": f"n{i}", "network_id": "n1", "share_type": "ceph"}).json()["host"] for i in range(4)]
    assert sorted(made) == ["node1", "node1", "node2", "node2"]


def test_a_type_that_no_node_has_is_refused(fs):
    seen(fs, "node1", types=("lvm",))
    r = fs.post("/share-networks", json={"name": "sn", "network_id": "n1", "share_type": "ceph"})
    assert r.status_code == 409 and "ceph" in r.json()["detail"] and ("POST", "/ports") not in fs.calls
    assert fs.post("/share-networks", json={"name": "sn", "network_id": "n1", "share_type": "tape"}).status_code == 422


def test_the_admin_sets_the_default_type(fs, monkeypatch):
    seen(fs, "node1")
    monkeypatch.setattr(fs.m.db, "DEFAULT_TYPE", "ceph")
    assert mk_net(fs)["share_type"] == "ceph"
    assert [(t["name"], t["default"], t["available"]) for t in fs.get("/share-types").json()["items"]] == [("lvm", False, True), ("ceph", True, True)]


def test_before_any_worker_has_spoken_the_node_of_the_settings_is_used(fs):
    assert mk_net(fs)["host"] == "node1"


def test_a_worker_of_before_counts_as_a_node_with_lvm(fs):
    fs.get("/internal/fs-agent/old1")
    assert mk_net(fs)["host"] == "old1"


def test_a_node_can_be_left_out(fs):
    seen(fs, "node1", room=90), seen(fs, "node2")
    assert fs.get("/nodes").status_code == 403 and fs.patch("/nodes/node1", json={"enabled": False}).status_code == 403
    admin(fs)
    assert fs.patch("/nodes/node1", json={"enabled": False}).json()["enabled"] is False
    assert fs.patch("/nodes/nope", json={"enabled": False}).status_code == 404
    assert mk_net(fs)["host"] == "node2"
    listed = {n["host"]: n for n in fs.get("/nodes").json()["items"]}
    assert listed["node2"]["share_networks"] == 1 and listed["node2"]["status"] == "up" and listed["node2"]["room_gb"] == {"lvm": 50, "ceph": 50}
    seen(fs, "node2", ago=100)
    assert {n["host"]: n["status"] for n in fs.get("/nodes").json()["items"]} == {"node1": "up", "node2": "silent"}


def test_a_snapshot_of_ceph_becomes_a_share_on_another_node(fs):
    a = two_nodes(fs)
    snap = mk_snap(fs, mk_share(fs, net=a)["id"])
    seen(fs, "node1", types=("lvm",))
    b = fs.post("/share-networks", json={"name": "b", "network_id": "n1", "share_type": "ceph"}).json()
    c = fs.post("/share-networks", json={"name": "c", "network_id": "n1", "share_type": "lvm"}).json()
    for n in (b, c):
        say(fs, n["host"], share_networks={n["id"]: {"was": "creating", "status": "active"}})
    assert b["host"] == "node2"
    r = fs.post("/shares", json={"name": "copy", "share_network_id": b["id"], "snapshot_id": snap["id"]})
    assert r.status_code == 201
    assert next(s for s in fs.get("/internal/fs-agent/node2").json()["shares"])["snapshot_of"] == snap["share_id"]
    r = fs.post("/shares", json={"name": "copy2", "share_network_id": c["id"], "snapshot_id": snap["id"]})
    assert r.status_code == 409 and "ceph" in r.json()["detail"]


# --- a node that is silent

def test_a_share_network_of_ceph_moves_when_its_node_is_silent(fs):
    nid = two_nodes(fs)
    s = mk_share(fs, net=nid)
    rounds(fs)
    assert net_of(fs, nid)["host"] == "node1"
    seen(fs, "node1", ago=61)
    rounds(fs)
    n = net_of(fs, nid)
    assert (n["host"], n["status"]) == ("node2", "moving") and n["ip"] == "10.0.0.50"
    assert work_of(fs, "node1") == {} and list(work_of(fs, "node2")) == [nid]
    assert ("PUT", "/internal/ports/port1/chassis") in fs.calls and fs.chassis == ["ch-node2"]
    assert fs.get(f"/shares/{s['id']}").json()["status"] == "available"
    assert [(k, e["old_host"], e["new_host"]) for k, e in fs.events if k == "share_network.move"] == [("share_network.move", "node1", "node2")]
    say(fs, "node1", share_networks={nid: {"was": "moving", "status": "error", "status_reason": "late"}}, shares={s["id"]: {"was": "available", "status": "error"}})
    assert net_of(fs, nid)["status"] == "moving" and fs.get(f"/shares/{s['id']}").json()["status"] == "available"   # what the old node says does not count
    say(fs, "node2", share_networks={nid: {"was": "moving", "status": "active"}})
    assert net_of(fs, nid)["status"] == "active"


def test_nothing_moves_when_the_service_itself_was_away(fs):
    nid = two_nodes(fs)
    seen(fs, "node1", ago=90), seen(fs, "node2", ago=90)   # nobody was heard
    rounds(fs)
    seen(fs, "node2", up=3)                                # one is back before the other
    rounds(fs)
    assert net_of(fs, nid)["host"] == "node1"
    seen(fs, "node2", up=61)                               # heard for as long as it takes to call the other one silent
    rounds(fs)
    assert net_of(fs, nid)["host"] == "node2"


def test_a_break_starts_the_time_of_a_node_again(fs):
    seen(fs, "node1", ago=30)
    fs.post("/internal/fs-agent/node1/alive", json={"chassis": "x", "room": {}})
    with fs.m.SessionLocal() as db:
        assert db.get(fs.m.Node, "node1").up_since > datetime.utcnow() - timedelta(seconds=5)
    seen(fs, "node1", ago=5)
    fs.post("/internal/fs-agent/node1/alive", json={"chassis": "x", "room": {}})
    with fs.m.SessionLocal() as db:
        assert db.get(fs.m.Node, "node1").up_since < datetime.utcnow() - timedelta(seconds=3000)


@pytest.mark.parametrize("kind", ["lvm", "ceph"])
def test_what_cannot_move_says_so_until_its_node_is_back(fs, kind):
    nid = two_nodes(fs, kind)
    s = mk_share(fs, net=nid)
    seen(fs, "node1", ago=61), seen(fs, "node2", types=("lvm",))
    rounds(fs), rounds(fs)
    n, share = net_of(fs, nid), fs.get(f"/shares/{s['id']}").json()
    assert (n["host"], n["status"], share["status"]) == ("node1", "error", "error") and "does not answer" in n["status_reason"] and "does not answer" in share["status_reason"]
    assert [k for k, _ in fs.events].count("share.error") == 1
    say(fs, "node1", share_networks={nid: {"was": "error", "status": "active"}}, shares={s["id"]: {"was": "error", "status": "available"}})
    seen(fs, "node1")
    rounds(fs)
    assert net_of(fs, nid)["status"] == "active" and fs.get(f"/shares/{s['id']}").json()["status_reason"] is None


def test_what_is_being_deleted_is_deleted_by_another_node(fs):
    nid = two_nodes(fs)
    fs.delete(f"/share-networks/{nid}")
    seen(fs, "node1", ago=61)
    rounds(fs)
    assert work_of(fs, "node2")[nid]["status"] == "deleting"


def test_the_port_is_told_again_when_networking_was_away(fs):
    nid = two_nodes(fs)
    fs.broken["/chassis"] = fs.m.requests.ConnectionError("down")
    seen(fs, "node1", ago=61)
    rounds(fs)
    assert net_of(fs, nid)["host"] == "node2" and "node" in net_of(fs, nid)["status_reason"]
    fs.broken.clear()
    work_of(fs, "node2")
    assert fs.chassis == ["ch-node2"]


# --- on request

def test_an_admin_moves_a_share_network(fs):
    nid = two_nodes(fs)
    assert fs.post(f"/share-networks/{nid}/move", json={}).status_code == 403
    admin(fs)
    for host, why in (("node1", "already"), ("node9", "node9")):
        r = fs.post(f"/share-networks/{nid}/move", json={"host": host})
        assert r.status_code == 409 and why in r.json()["detail"]
    r = fs.post(f"/share-networks/{nid}/move", json={})
    assert r.status_code == 202 and (r.json()["host"], r.json()["status"]) == ("node1", "moving")
    assert work_of(fs, "node1")[nid]["leave"] is True and work_of(fs, "node2") == {}
    say(fs, "node1", share_networks={nid: {"was": "moving", "status": "left"}})
    assert net_of(fs, nid)["host"] == "node2" and work_of(fs, "node2")[nid]["leave"] is False
    assert fs.chassis == ["ch-node2"] and [k for k, _ in fs.events].count("share_network.move") == 1


def test_a_node_that_does_not_let_go_is_not_waited_for_forever(fs):
    nid = two_nodes(fs)
    admin(fs)
    fs.post(f"/share-networks/{nid}/move", json={"host": "node2"})
    rounds(fs)
    assert net_of(fs, nid)["host"] == "node1"
    with fs.m.SessionLocal() as db:
        db.get(fs.m.ShareNetwork, nid).move_at -= timedelta(seconds=61)
        db.commit()
    rounds(fs)
    assert net_of(fs, nid)["host"] == "node2"


def test_a_disk_of_a_node_stays_there(fs):
    nid = two_nodes(fs, "lvm")
    admin(fs)
    r = fs.post(f"/share-networks/{nid}/move", json={"host": "node2"})
    assert r.status_code == 409 and "lvm" in r.json()["detail"]


def test_a_node_that_is_drained_is_left(fs, monkeypatch):
    nid, stays = two_nodes(fs), mk_net(fs, "local")["id"]
    monkeypatch.setattr(fs.m.peers, "draining", lambda: {"node1"})
    rounds(fs)
    assert work_of(fs, "node1")[nid]["leave"] is True
    if stays in work_of(fs, "node1"):
        assert work_of(fs, "node1")[stays]["leave"] is False
    say(fs, "node1", share_networks={nid: {"was": "moving", "status": "left"}})
    rounds(fs)
    assert net_of(fs, nid)["host"] == "node2"


def test_on_a_routed_network_only_a_node_that_reaches_the_segment_takes_it(fs, monkeypatch):
    nid = two_nodes(fs)
    seen(fs, "node3")
    fs.reach = ["node3"]
    seen(fs, "node1", ago=61)
    rounds(fs)
    assert net_of(fs, nid)["host"] == "node3"
