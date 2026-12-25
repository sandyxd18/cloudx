"""Snapshots, shares made from them, going back to one, and sizes: what may be asked, and what the worker's answer does."""
import pytest

from tests.file_store.conftest import activate, mk_net, mk_share, mk_snap, report

GB = 2 ** 30


def show(fs, share):
    return fs.get(f"/shares/{share['id']}").json()


def agent(fs):
    return fs.get("/internal/fs-agent/node1").json()


def test_a_snapshot_is_made_and_deleted_by_the_worker(fs):
    s = mk_share(fs, size=2)
    snap = mk_snap(fs, s["id"], ready=False)
    assert (snap["status"], snap["size_gb"], snap["share_id"], snap["project_id"]) == ("creating", 2, s["id"], "p1")
    assert agent(fs)["snapshots"] == [{"id": snap["id"], "share_id": s["id"], "size_gb": 2, "status": "creating"}]

    report(fs, snapshots={snap["id"]: "available"})
    assert fs.get("/snapshots").json()["items"][0]["status"] == "available"
    assert fs.get(f"/snapshots?share_id={s['name']}").json()["items"][0]["id"] == snap["id"]

    assert fs.delete(f"/shares/{s['id']}").status_code == 409   # its snapshots are in the same place
    assert fs.delete("/snapshots/snap").status_code == 202
    report(fs, snapshots={snap["id"]: "deleted"})
    assert fs.get(f"/snapshots/{snap['id']}").status_code == 404
    assert fs.delete(f"/shares/{s['id']}").status_code == 202


def test_only_an_available_share_has_its_snapshot_taken(fs):
    s = mk_share(fs, ready=False)
    r = fs.post("/snapshots", json={"share_id": s["id"], "name": "x"})
    assert r.status_code == 409 and "creating" in r.json()["detail"]


def test_a_share_from_a_snapshot(fs):
    s = mk_share(fs, size=2)
    snap = mk_snap(fs, s["id"])
    body = {"name": "copy", "share_network_id": "sn", "snapshot_id": "snap"}
    assert fs.post("/shares", json=body | {"size_gb": 1}).status_code == 409   # smaller than what is in it
    c = fs.post("/shares", json=body).json()
    assert (c["size_gb"], c["snapshot_id"], c["status"]) == (2, snap["id"], "creating")
    assert next(x for x in agent(fs)["shares"] if x["id"] == c["id"])["snapshot_id"] == snap["id"]

    assert fs.delete(f"/snapshots/{snap['id']}").status_code == 409   # being read
    report(fs, shares={c["id"]: "available"})
    assert fs.delete(f"/snapshots/{snap['id']}").status_code == 202


def test_a_share_from_a_snapshot_is_on_the_same_node(fs):
    s = mk_share(fs)
    snap = mk_snap(fs, s["id"])
    far = mk_net(fs, "far")
    activate(fs, far["id"])
    with fs.m.SessionLocal() as db:
        db.get(fs.m.ShareNetwork, far["id"]).host = "node2"
        db.commit()
    r = fs.post("/shares", json={"name": "copy", "share_network_id": "far", "snapshot_id": snap["id"]})
    assert r.status_code == 409 and "node" in r.json()["detail"]


def test_going_back_to_a_snapshot(fs):
    s = mk_share(fs, size=2)
    snap = mk_snap(fs, s["id"])
    other = mk_snap(fs, mk_share(fs, "other")["id"], "of-other")
    fs.post(f"/shares/{s['id']}/extend", json={"size_gb": 5})
    assert fs.post("/shares/s/revert", json={"snapshot_id": "snap"}).status_code == 409   # still growing
    report(fs, shares={s["id"]: "available"})
    assert fs.post("/shares/s/revert", json={"snapshot_id": other["id"]}).status_code == 409

    r = fs.post("/shares/s/revert", json={"snapshot_id": "snap"})
    assert r.status_code == 200 and (r.json()["status"], r.json()["size_gb"]) == ("reverting", 2)
    first = next(x for x in agent(fs)["shares"] if x["id"] == s["id"])
    assert first["revert_to"] == snap["id"] and first["task"]
    assert fs.delete("/snapshots/snap").status_code == 409
    report(fs, shares={s["id"]: "available"})

    fs.post("/shares/s/revert", json={"snapshot_id": "snap"})   # the same one again is a new task
    assert next(x for x in agent(fs)["shares"] if x["id"] == s["id"])["task"] != first["task"]


def test_a_share_is_not_made_smaller_than_its_files(fs):
    s = mk_share(fs, size=10)
    report(fs, shares={s["id"]: {"used_bytes": 4 * GB}})
    assert show(fs, s)["used_bytes"] == 4 * GB and show(fs, s)["status"] == "available"
    r = fs.post("/shares/s/shrink", json={"size_gb": 4})
    assert r.status_code == 409 and "4.0 GB" in r.json()["detail"]
    assert fs.post("/shares/s/shrink", json={"size_gb": 10}).status_code == 409
    r = fs.post("/shares/s/shrink", json={"size_gb": 5}).json()
    assert (r["status"], r["size_gb"]) == ("shrinking", 5)


def test_a_refused_change_gives_the_size_back_and_says_why(fs):
    s = mk_share(fs, size=2)
    fs.post("/shares/s/extend", json={"size_gb": 900})
    report(fs, shares={s["id"]: {"status": "available", "size_gb": 2, "status_reason": "no room"}})
    got = show(fs, s)
    assert (got["status"], got["size_gb"], got["status_reason"]) == ("available", 2, "no room")
    assert fs.post("/shares/s/extend", json={"size_gb": 3}).json()["status_reason"] is None


# --- answers of the worker

def test_an_answer_about_an_older_request_does_not_undo_a_newer_one(fs):
    s = mk_share(fs)
    fs.post("/shares/s/extend", json={"size_gb": 3})
    fs.post("/internal/fs-agent/node1/report", json={"shares": {s["id"]: {"was": "available", "status": "error", "status_reason": "x"}}})
    assert show(fs, s)["status"] == "extending"
    fs.delete("/shares/s")
    for given in ({"was": "extending", "status": "available"}, "available", "error"):   # the last two: a worker of 1.0
        fs.post("/internal/fs-agent/node1/report", json={"shares": {s["id"]: given}})
        assert show(fs, s)["status"] == "deleting"


def test_a_worker_of_1_0_cannot_say_that_it_did_what_it_does_not_know(fs):
    s = mk_share(fs, size=5)
    fs.post("/shares/s/shrink", json={"size_gb": 3})
    fs.post("/internal/fs-agent/node1/report", json={"shares": {s["id"]: "available"}})
    assert show(fs, s)["status"] == "shrinking"
    fs.post("/internal/fs-agent/node1/report", json={"shares": {s["id"]: "deleted"}})   # nobody asked for that
    assert show(fs, s)["status"] == "shrinking"


def test_errors_have_a_reason_and_go_away(fs):
    s = mk_share(fs, ready=False)
    report(fs, shares={s["id"]: {"status": "error", "status_reason": "its disk does not mount"}})
    assert show(fs, s)["status_reason"] == "its disk does not mount"
    assert [k for k, _ in fs.events] == ["share.create", "share.error"] and fs.events[1][1]["reason"] == "its disk does not mount"
    report(fs, shares={s["id"]: {"status": "error", "status_reason": "another"}})
    assert len(fs.events) == 2   # one event for one failure
    report(fs, shares={s["id"]: "available"})
    assert (show(fs, s)["status"], show(fs, s)["status_reason"]) == ("available", None)


def test_events_tell_who_did_what(fs):
    fs.who.update(sub="u1", username="ani")
    s = mk_share(fs, size=2)
    snap = mk_snap(fs, s["id"])
    fs.post("/shares/s/extend", json={"size_gb": 3})
    report(fs, shares={s["id"]: "available"})
    fs.post("/shares/s/revert", json={"snapshot_id": snap["id"]})
    report(fs, shares={s["id"]: "available"})
    report(fs, snapshots={snap["id"]: "available"})
    fs.delete("/snapshots/snap")
    report(fs, snapshots={snap["id"]: "deleted"})
    fs.delete("/shares/s")
    report(fs, shares={s["id"]: "deleted"})
    assert [(k, p.get("change")) for k, p in fs.events] == [("share.create", None), ("share.update", "extend"), ("share.update", "revert"), ("share.delete", None)]
    assert all(p["share_id"] == s["id"] and p["project_id"] == "p1" for _, p in fs.events)
    from shared.events import TYPES
    assert {k for k, _ in fs.events} | {"share.error"} <= set(TYPES)


# --- quotas

@pytest.mark.parametrize("limits, detail", [
    ({"max_shares": 1}, "max_shares is 1, 1 in use, 1 more asked"), ({"max_share_gb": 4}, "max_share_gb is 4, 3 in use, 2 more asked"),
    ({"domain": {"domain_id": "d", "project_ids": ["p1", "p2"], "caps": {"max_shares": 1}}}, "Domain quota exceeded: max_shares (1) reached")])
def test_a_share_beyond_the_quota(fs, quota, limits, detail):
    mk_share(fs, size=3)
    quota(**limits)
    r = fs.post("/shares", json={"name": "b", "size_gb": 2, "share_network_id": "sn"})
    assert r.status_code == 413 and detail in r.json()["detail"]


def test_growing_and_snapshots_count_too(fs, quota):
    s = mk_share(fs, size=3)
    quota(max_share_gb=6, max_share_snapshots=1)
    assert fs.post("/shares/s/extend", json={"size_gb": 7}).status_code == 413
    mk_snap(fs, s["id"])   # 3 + 3: a snapshot keeps the room of its share
    assert fs.post("/shares/s/extend", json={"size_gb": 4}).status_code == 413
    quota(max_share_snapshots=1, max_share_gb=100)
    assert "max_share_snapshots" in fs.post("/snapshots", json={"share_id": "s", "name": "b"}).json()["detail"]
    quota(max_shares=0, max_share_gb=0)   # over it already: what is there goes on
    assert fs.post("/shares/s/shrink", json={"size_gb": 2}).status_code == 200


# --- names and roles

def test_names_do_as_well_as_ids(fs):
    s = mk_share(fs)
    assert fs.get("/share-networks/sn").json()["name"] == "sn" and fs.get("/shares/s").json()["id"] == s["id"]
    assert fs.patch("/shares/s", json={"name": "t"}).json()["name"] == "t"
    assert fs.patch("/share-networks/sn", json={"name": "sm"}).json()["name"] == "sm"
    fs.post("/shares/t/access", json={"to": "10.0.0.5"})
    assert fs.delete("/shares/t/access/10.0.0.5").status_code == 204
    mk_share(fs, "u")
    assert fs.patch("/shares/u", json={"name": "t"}).status_code == 409


def test_two_networks_of_one_name_are_refused(fs):
    mk_net(fs)
    assert fs.post("/share-networks", json={"name": "sn", "network_id": "n1"}).status_code == 409
    assert fs.calls.count(("POST", "/ports")) == 1
    mk_net(fs, "other")
    with fs.m.SessionLocal() as db:   # made before names had to differ
        db.query(fs.m.ShareNetwork).filter_by(name="other").update({"name": "sn"})
        db.commit()
    r = fs.get("/share-networks/sn")
    assert r.status_code == 409 and "use the id" in r.json()["detail"]


def test_another_project_sees_and_does_nothing(fs):
    s = mk_share(fs)
    snap = mk_snap(fs, s["id"])
    fs.who.update(project_id="p2")
    for ref in (snap["id"], "snap"):
        assert fs.get(f"/snapshots/{ref}").status_code == 404 and fs.delete(f"/snapshots/{ref}").status_code == 404
        assert fs.post(f"/shares/{s['id']}/revert", json={"snapshot_id": ref}).status_code == 404
    assert fs.get("/snapshots").json()["items"] == []
    assert fs.post("/snapshots", json={"share_id": s["id"], "name": "x"}).status_code == 404
    mine = mk_net(fs, "mine")
    activate(fs, mine["id"])
    assert fs.post("/shares", json={"name": "c", "share_network_id": "mine", "snapshot_id": snap["id"]}).status_code == 404


def test_the_project_is_locked_before_its_shares_are_counted(monkeypatch):
    """Else two requests at the same moment both get the last place."""
    import importlib
    access = importlib.import_module("services.file_store.app.access")

    class R:
        raise_for_status = staticmethod(lambda: None)
        json = staticmethod(lambda: {"max_shares": 5})
    done = []
    monkeypatch.setattr(access.requests, "get", lambda *a, **k: R)
    monkeypatch.setattr(access, "lock_domain", lambda db, key: done.append(key), raising=False)
    monkeypatch.setitem(access.USED, "max_shares", lambda db, ids: done.append("count") or 0)
    access.check_quota(None, "p1", max_shares=1)
    assert done == ["file-store:p1", "count"]
