"""Share networks that speak SMB: where they go, their password, and what their shares are called."""
from shared.nt_hash import nt_hash

from tests.file_store.conftest import activate, mk_net, mk_share
from tests.file_store.test_nodes_and_moves import admin, net_of, rounds, seen, work_of


def smb_node(c, host, **more):
    seen(c, host, protocols=("nfs", "smb"), **more)


def mk_smb(c, name="win", **more):
    r = c.post("/share-networks", json={"name": name, "network_id": "n1", "protocol": "smb", **more})
    assert r.status_code == 201, r.text
    return r.json()


def test_without_a_word_it_is_nfs(fs):
    seen(fs, "node1")
    n = mk_net(fs)
    assert n["protocol"] == "nfs" and "password" not in n and n["username"] is None
    assert work_of(fs, "node1")[n["id"]]["protocol"] == "nfs" and "smb_hash" not in work_of(fs, "node1")[n["id"]]
    assert fs.post("/share-networks", json={"name": "x", "network_id": "n1", "protocol": "ftp"}).status_code == 422


def test_the_password_is_shown_once_and_only_its_hash_is_kept(fs):
    smb_node(fs, "node1")
    n = mk_smb(fs)
    assert n["username"] == f"fs-{n['id'][:8]}" and len(n["password"]) >= 24 and n["password"].isalnum()
    assert "password" not in net_of(fs, n["id"]) and net_of(fs, n["id"])["username"] == n["username"]
    assert all("password" not in x for x in fs.get("/share-networks").json()["items"])
    assert work_of(fs, "node1")[n["id"]]["smb_hash"] == nt_hash(n["password"])
    assert n["password"] not in fs.get("/internal/fs-agent/node1").text


def test_a_new_password(fs):
    smb_node(fs, "node1")
    n = mk_smb(fs)
    r = fs.post("/share-networks/win/password")
    assert r.status_code == 200 and r.json() == {"username": n["username"], "password": r.json()["password"]} and r.json()["password"] != n["password"]
    assert work_of(fs, "node1")[n["id"]]["smb_hash"] == nt_hash(r.json()["password"])
    mk_net(fs)
    r = fs.post("/share-networks/sn/password")
    assert r.status_code == 409 and "NFS" in r.json()["detail"]
    fs.who.update(project_id="p2")
    assert fs.post(f"/share-networks/{n['id']}/password").status_code == 404


def test_it_goes_to_a_node_that_has_samba(fs):
    seen(fs, "node1", room=900)
    assert fs.post("/share-networks", json={"name": "w", "network_id": "n1", "protocol": "smb"}).status_code == 409
    smb_node(fs, "node2", room=10)
    assert mk_smb(fs)["host"] == "node2" and mk_net(fs)["host"] == "node1"


def test_before_any_node_spoke_there_is_only_nfs(fs):
    r = fs.post("/share-networks", json={"name": "w", "network_id": "n1", "protocol": "smb"})
    assert r.status_code == 409 and "SMB" in r.json()["detail"]
    assert mk_net(fs)["host"] == "node1"


def test_it_only_moves_to_a_node_that_has_samba(fs):
    smb_node(fs, "node1", ago=120)
    seen(fs, "node2")
    with fs.m.SessionLocal() as db:
        db.get(fs.m.Node, "node1").last_seen = fs.m.nodes.now()
        db.commit()
    n = mk_smb(fs, share_type="ceph")
    activate(fs, n["id"])
    admin(fs)
    assert fs.post("/share-networks/win/move", json={}).status_code == 409
    smb_node(fs, "node1", ago=120)
    seen(fs, "node2")
    rounds(fs)
    assert (net_of(fs, n["id"])["host"], net_of(fs, n["id"])["status"]) == ("node1", "error")
    smb_node(fs, "node3")
    rounds(fs)
    assert (net_of(fs, n["id"])["host"], net_of(fs, n["id"])["status"]) == ("node3", "moving")


def test_names_and_port_of_its_shares(fs):
    smb_node(fs, "node1")
    n = mk_smb(fs)
    activate(fs, n["id"])
    s = mk_share(fs, net=n["id"])
    s = fs.get(f"/shares/{s['id']}").json()
    assert (s["protocol"], s["export_location"], s["export_location_ro"]) == ("SMB", f"//10.0.0.50/{s['id']}", f"//10.0.0.50/{s['id']}-ro")
    fs.port = 445
    assert fs.post(f"/shares/{s['id']}/access", json={"to": "10.0.0.5"}).status_code == 201
    assert fs.ingress == ["10.0.0.5/32"]


def test_a_share_of_nfs_has_one_name(fs):
    s = mk_share(fs)
    s = fs.get(f"/shares/{s['id']}").json()
    assert (s["protocol"], s["export_location"], s["export_location_ro"]) == ("NFS", f"10.0.0.50:/{s['id']}", None)


def test_the_types_say_what_they_speak(fs):
    seen(fs, "node1", types=("lvm",))
    smb_node(fs, "node2", types=("ceph",))
    assert {t["name"]: t["protocols"] for t in fs.get("/share-types").json()["items"]} == {"lvm": ["nfs"], "ceph": ["nfs", "smb"]}
