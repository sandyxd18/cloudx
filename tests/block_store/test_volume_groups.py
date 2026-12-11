"""Generic volume groups (M2 part 4): group types (admin), groups whose members are volumes of the types the group allows
(one group per volume), group snapshots taken volume by volume, groups made from a group snapshot or another group, and
the delete rules (a group with volumes needs delete_volumes; a member volume may be deleted and leaves its group).

The routes are driven through a TestClient with the real auth dependencies; the worker casts are captured."""
import json

import pytest
import requests
from fastapi.testclient import TestClient
from shared.auth_middleware import require_auth
from tests.stack import fresh_service

TOKEN = "s3cret"
OWNER = {"project_id": "p1", "role": "member", "roles": ["member"], "sub": "u-owner", "scope_type": "project"}
OTHER = {"project_id": "p2", "role": "member", "roles": ["member"], "sub": "u-other", "scope_type": "project"}
ADMIN = {"project_id": "admin", "role": "admin", "roles": ["admin"], "sub": "u-admin", "scope_type": "project"}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("INTERNAL_TOKEN", TOKEN)
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    monkeypatch.setenv("STORAGE_LVM_DRIVER", "true")
    monkeypatch.setenv("STORAGE_CEPH_RBD_DRIVER", "true")
    svc = fresh_service("block_store", monkeypatch, tmp_path)
    who = {}
    svc.app.dependency_overrides[require_auth] = lambda: dict(who)
    casts = []

    def no_auth_api(url, **kw):
        raise requests.ConnectionError("auth-api is not part of this test")

    monkeypatch.setattr(requests, "get", no_auth_api)
    monkeypatch.setattr(svc.clients, "cast_to_worker", lambda method, payload: casts.append((method, payload)))
    monkeypatch.setattr(svc.clients, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    monkeypatch.setattr(svc.clients, "server_placement", lambda server_id: None)
    with svc.SessionLocal() as db:
        for name, backend in (("gp2", "lvm"), ("fast", "lvm"), ("ceph", "ceph")):
            db.add(svc.VolumeType(name=name, backend=backend))
        db.add(svc.GroupType(id="t-def", name="default", specs=json.dumps({"consistent_snapshot": False})))
        db.add(svc.GroupType(id="t-con", name="consistency", specs=json.dumps({"consistent_snapshot": True})))
        for vid, name, vtype, project, status in (("v1", "a", "gp2", "p1", "available"), ("v2", "b", "gp2", "p1", "available"),
                                                  ("v3", "c", "ceph", "p1", "available"), ("v4", "d", "gp2", "p1", "in-use"),
                                                  ("vx", "x", "gp2", "p2", "available")):
            db.add(svc.Volume(id=vid, name=name, size_gb=2, status=status, path=f"/dev/vg/{name}",
                              backend="ceph" if vtype == "ceph" else "lvm", volume_type=vtype, project_id=project,
                              attached_to_server_id="srv-1" if status == "in-use" else None))
        db.commit()

    def as_(identity):
        who.clear()
        who.update(identity)

    def row(model, rid):
        with svc.SessionLocal() as s:
            obj = s.get(model, rid)
            if obj is not None:
                s.expunge(obj)
            return obj

    def update(model, rid, **values):
        with svc.SessionLocal() as s:
            obj = s.get(model, rid)
            for k, v in values.items():
                setattr(obj, k, v)
            s.commit()

    as_(OWNER)
    return type("Env", (), {"svc": svc, "client": TestClient(svc.app), "casts": casts, "as_": staticmethod(as_),
                            "row": staticmethod(row), "update": staticmethod(update)})


def _group(env, name="g", types=("gp2",), volumes=(), group_type=None):
    body = {"name": name, "volume_types": list(types), "volumes": list(volumes)}
    if group_type:
        body["group_type"] = group_type
    r = env.client.post("/groups", json=body)
    assert r.status_code in (201, 202), r.text
    return r.json()


# ── group types ─────────────────────────────────────────────────────────────────

def test_an_admin_makes_a_group_type_and_a_member_may_only_read_them(env):
    env.as_(ADMIN)
    r = env.client.post("/group-types", json={"name": "gold", "specs": {"consistent_snapshot": "true"}})
    assert r.status_code == 201, r.text
    assert r.json()["specs"] == {"consistent_snapshot": True}
    assert r.json()["consistent_snapshot"] is True   # what the CLI list and the dashboard show
    assert env.client.post("/group-types", json={"name": "gold"}).status_code == 409
    assert env.client.post("/group-types", json={"name": "bad", "specs": {"consistent_snapshot": "maybe"}}).status_code == 400
    env.as_(OWNER)
    assert env.client.post("/group-types", json={"name": "mine"}).status_code == 403
    names = {t["name"] for t in env.client.get("/group-types").json()["group_types"]}
    assert names == {"default", "consistency", "gold"}
    assert env.client.get("/group-types/gold").json()["specs"] == {"consistent_snapshot": True}


def test_a_group_type_in_use_cannot_be_deleted_and_its_specs_can_change(env):
    _group(env)
    env.as_(ADMIN)
    assert env.client.delete("/group-types/default").status_code == 409
    r = env.client.patch("/group-types/default", json={"description": "plain", "specs": {"consistent_snapshot": False, "x": "y"}})
    assert r.status_code == 200 and r.json()["specs"] == {"consistent_snapshot": False, "x": "y"}
    r = env.client.post("/group-types", json={"name": "spare"})
    assert env.client.delete(f"/group-types/{r.json()['id']}").status_code == 200
    assert env.row(env.svc.GroupType, r.json()["id"]) is None


# ── groups and their members ────────────────────────────────────────────────────

def test_a_group_takes_volumes_of_the_types_it_allows(env):
    g = _group(env, volumes=["a"])
    assert g["group_type"] == "default" and g["consistent_snapshot"] is False
    assert g["volume_types"] == ["gp2"] and g["volumes"] == ["v1"] and g["status"] == "available"
    assert env.row(env.svc.Volume, "v1").group_id == g["id"]
    assert env.client.get("/volumes/v1").json()["group_id"] == g["id"]


def test_a_group_needs_a_volume_type_that_exists(env):
    assert env.client.post("/groups", json={"name": "g"}).status_code == 400
    assert env.client.post("/groups", json={"name": "g", "volume_types": ["nope"]}).status_code == 400
    assert env.client.post("/groups", json={"name": "g", "volume_types": ["gp2"], "group_type": "nope"}).status_code == 404


def test_a_volume_of_another_type_or_in_another_group_is_refused(env):
    g = _group(env, volumes=["a"])
    r = env.client.post(f"/groups/{g['id']}/action", json={"add_volumes": {"volumes": ["c"]}})
    assert r.status_code == 409 and "ceph" in r.json()["detail"]
    other = _group(env, name="g2")
    r = env.client.post(f"/groups/{other['id']}/action", json={"add_volumes": {"volumes": ["a"]}})
    assert r.status_code == 409 and "group 'g'" in r.json()["detail"]
    assert env.client.post("/groups", json={"name": "g3", "volume_types": ["gp2"], "volumes": ["a"]}).status_code == 409
    assert env.row(env.svc.Volume, "v1").group_id == g["id"]


def test_a_volume_made_before_volume_types_may_join_any_group(env):
    env.update(env.svc.Volume, "v2", volume_type=None)
    g = _group(env, volumes=["b"], types=("ceph",))
    assert g["volumes"] == ["v2"]


def test_a_volume_of_another_project_is_not_found_and_neither_is_its_group(env):
    g = _group(env)
    r = env.client.post(f"/groups/{g['id']}/action", json={"add_volumes": {"volumes": ["vx"]}})
    assert r.status_code == 404
    env.as_(OTHER)
    assert env.client.get(f"/groups/{g['id']}").status_code == 404
    assert env.client.get("/groups").json()["groups"] == []
    assert env.client.post(f"/groups/{g['id']}/action", json={"add_volumes": {"volumes": ["vx"]}}).status_code == 404
    assert env.client.delete(f"/groups/{g['id']}").status_code == 404


def test_an_admin_cannot_put_a_volume_of_another_project_in_a_group(env):
    g = _group(env)
    env.as_(ADMIN)
    r = env.client.post(f"/groups/{g['id']}/action", json={"add_volumes": {"volumes": ["vx"]}})
    assert r.status_code == 409 and env.row(env.svc.Volume, "vx").group_id is None


def test_removing_a_volume_that_is_not_in_the_group_is_refused(env):
    g = _group(env, volumes=["a"])
    assert env.client.post(f"/groups/{g['id']}/action", json={"remove_volumes": {"volumes": ["b"]}}).status_code == 409
    r = env.client.post(f"/groups/{g['id']}/action", json={"remove_volumes": {"volumes": ["a"]}})
    assert r.status_code == 200 and r.json()["volumes"] == []
    assert env.row(env.svc.Volume, "v1").group_id is None


def test_a_group_can_be_renamed_but_not_to_a_name_in_use(env):
    g = _group(env)
    _group(env, name="taken")
    assert env.client.patch(f"/groups/{g['id']}", json={"name": "taken"}).status_code == 409
    r = env.client.patch(f"/groups/{g['id']}", json={"name": "new", "description": "d"})
    assert r.status_code == 200 and r.json()["name"] == "new" and r.json()["description"] == "d"


def test_the_groups_quota_is_kept(env):
    with env.svc.SessionLocal() as s:
        s.add(env.svc.VolumeQuota(project_id="p1", groups=1))
        s.commit()
    _group(env)
    r = env.client.post("/groups", json={"name": "g2", "volume_types": ["gp2"]})
    assert r.status_code == 413


def test_the_quota_usage_counts_the_projects_own_groups_and_snapshots(env):
    _group(env)
    with env.svc.SessionLocal() as db:
        db.add(env.svc.Snapshot(id="s-p1", name="s1", volume_id="v1", size_gb=2, status="available", project_id="p1"))
        db.add(env.svc.Snapshot(id="s-p2", name="s2", volume_id="vx", size_gb=2, status="available", project_id="p2"))
        db.commit()
    usage = env.client.get("/os-quota-sets/p1?usage=true").json()
    assert usage["groups"] == 10 and usage["usage"]["groups"] == 1
    assert usage["usage"]["snapshots"] == 1   # another project's snapshots are not counted


def test_a_new_volume_can_be_made_in_a_group_of_its_type(env):
    g = _group(env)
    assert env.client.post("/volumes", json={"name": "n1", "size_gb": 1, "volume_type": "ceph", "group": g["id"]}).status_code == 409
    r = env.client.post("/volumes", json={"name": "n2", "size_gb": 1, "volume_type": "gp2", "group": "g"})
    assert r.status_code in (200, 201, 202), r.text
    assert env.row(env.svc.Volume, r.json()["id"]).group_id == g["id"]


def test_a_member_cannot_be_retyped_to_a_type_the_group_does_not_allow(env):
    g = _group(env, types=("gp2", "fast"), volumes=["a"])
    r = env.client.post("/volumes/v1/action", json={"os-retype": {"new_type": "fast"}})
    assert r.status_code == 200, r.text
    env.update(env.svc.VolumeGroup, g["id"], volume_types=json.dumps(["fast"]))
    r = env.client.post("/volumes/v1/action", json={"os-retype": {"new_type": "gp2"}})
    assert r.status_code == 409 and "group" in r.json()["detail"]


# ── deleting ───────────────────────────────────────────────────────────────────

def test_a_group_with_volumes_is_deleted_only_with_its_volumes(env):
    g = _group(env, volumes=["a", "b"])
    r = env.client.delete(f"/groups/{g['id']}")
    assert r.status_code == 409 and "delete_volumes" in r.json()["detail"]
    r = env.client.delete(f"/groups/{g['id']}?delete_volumes=true")
    assert r.status_code == 202, r.text
    assert env.row(env.svc.VolumeGroup, g["id"]) is None
    assert sorted(p["volume_id"] for m, p in env.casts if m == "delete_volume") == ["v1", "v2"]
    assert env.row(env.svc.Volume, "v1").status == "deleting"


def test_delete_volumes_is_refused_when_a_volume_is_attached_or_has_snapshots(env):
    g = _group(env, volumes=["a", "d"])
    r = env.client.delete(f"/groups/{g['id']}?delete_volumes=true")
    assert r.status_code == 409 and env.row(env.svc.Volume, "v1").status == "available"
    env.client.post(f"/groups/{g['id']}/action", json={"remove_volumes": {"volumes": ["d"]}})
    with env.svc.SessionLocal() as s:
        s.add(env.svc.Snapshot(id="s1", name="s1", volume_id="v1", size_gb=2, status="available", project_id="p1"))
        s.commit()
    assert env.client.delete(f"/groups/{g['id']}?delete_volumes=true").status_code == 409
    assert env.casts == []


def test_an_empty_group_is_deleted_but_not_while_it_has_group_snapshots(env):
    g = _group(env)
    with env.svc.SessionLocal() as s:
        s.add(env.svc.GroupSnapshot(id="gs1", name="gs1", group_id=g["id"], status="available", project_id="p1"))
        s.commit()
    assert env.client.delete(f"/groups/{g['id']}").status_code == 409
    with env.svc.SessionLocal() as s:
        s.delete(s.get(env.svc.GroupSnapshot, "gs1"))
        s.commit()
    assert env.client.delete(f"/groups/{g['id']}").status_code == 202


def test_a_member_volume_may_be_deleted_and_leaves_its_group(env):
    g = _group(env, volumes=["a"])
    assert env.client.delete("/volumes/v1").status_code == 200
    assert env.row(env.svc.Volume, "v1").group_id is None
    assert env.client.get(f"/groups/{g['id']}").json()["volumes"] == []


# ── group snapshots ────────────────────────────────────────────────────────────

def test_a_group_snapshot_snapshots_every_member_and_is_available_when_they_are(env):
    g = _group(env, volumes=["a", "b"])
    r = env.client.post("/group-snapshots", json={"name": "gs", "group": "g"})
    assert r.status_code == 201, r.text
    gs = r.json()
    assert gs["status"] == "creating" and len(gs["snapshots"]) == 2
    sent = [p for m, p in env.casts if m == "create_snapshot"]
    assert sorted(p["volume_id"] for p in sent) == ["v1", "v2"]
    for sid in gs["snapshots"]:
        snap = env.row(env.svc.Snapshot, sid)
        assert snap.group_snapshot_id == gs["id"] and snap.name in ("gs-a", "gs-b")
        env.update(env.svc.Snapshot, sid, status="available", path=f"/dev/vg/{sid}")
    assert env.client.get(f"/group-snapshots/{gs['id']}").json()["status"] == "available"
    assert env.client.get("/group-snapshots").json()["group_snapshots"][0]["group_id"] == g["id"]


def test_a_group_snapshot_is_in_error_when_a_member_snapshot_failed(env):
    _group(env, volumes=["a", "b"])
    gs = env.client.post("/group-snapshots", json={"name": "gs", "group": "g"}).json()
    env.update(env.svc.Snapshot, gs["snapshots"][0], status="error")
    body = env.client.get(f"/group-snapshots/{gs['id']}").json()
    assert body["status"] == "error" and body["error_message"]


def test_an_empty_group_has_no_group_snapshot(env):
    _group(env)
    assert env.client.post("/group-snapshots", json={"name": "gs", "group": "g"}).status_code == 400


def test_a_member_snapshot_goes_only_with_its_group_snapshot(env):
    _group(env, volumes=["a"])
    gs = env.client.post("/group-snapshots", json={"name": "gs", "group": "g"}).json()
    sid = gs["snapshots"][0]
    env.update(env.svc.Snapshot, sid, status="available", path="/dev/vg/s")
    r = env.client.delete(f"/snapshots/{sid}")
    assert r.status_code == 409 and "group snapshot" in r.json()["detail"]
    env.casts.clear()
    assert env.client.delete(f"/group-snapshots/{gs['id']}").status_code == 202
    assert env.row(env.svc.GroupSnapshot, gs["id"]) is None
    assert [p["snapshot_id"] for m, p in env.casts if m == "delete_snapshot"] == [sid]


def test_a_consistent_group_snapshot_is_one_message_that_pauses_the_guests(env, monkeypatch):
    placed = {"srv-1": {"host": "comp01", "libvirt_domain_name": "dom-1"}}
    monkeypatch.setattr(env.svc.clients, "server_placement", lambda server_id: placed.get(server_id))
    env.update(env.svc.Volume, "v1", host="st2", encryption_key_id="key-1")
    _group(env, volumes=["a", "d"], group_type="consistency")
    r = env.client.post("/group-snapshots", json={"name": "gs", "group": "g"})
    assert r.status_code == 201, r.text
    gs = r.json()
    [(method, msg)] = env.casts
    assert method == "create_group_snapshot" and msg["group_snapshot_id"] == gs["id"]
    assert msg["guests"] == [{"host": "comp01", "libvirt_domain_name": "dom-1"}]
    assert msg["host"] == "st2"   # sent to the worker of the LVM volume's node
    members = {m["volume_id"]: m for m in msg["members"]}
    assert set(members) == {"v1", "v4"} and members["v1"]["host"] == "st2"
    assert sorted(m["snapshot_id"] for m in msg["members"]) == sorted(gs["snapshots"])
    snap = env.row(env.svc.Snapshot, members["v1"]["snapshot_id"])
    assert snap.status == "creating" and snap.group_snapshot_id == gs["id"]
    assert snap.encryption_key_id == "key-1"   # restored, the snapshot still opens with its volume's key


def test_a_consistent_snapshot_refuses_a_multiattach_volume_in_use(env):
    env.update(env.svc.Volume, "v4", multiattach=True)
    _group(env, volumes=["d"], group_type="consistency")
    r = env.client.post("/group-snapshots", json={"name": "gs", "group": "g"})
    assert r.status_code == 409 and "multi-attach" in r.json()["detail"]
    assert env.casts == [] and env.client.get("/group-snapshots").json()["group_snapshots"] == []


def test_a_consistent_snapshot_of_volumes_no_server_uses_pauses_nothing(env):
    _group(env, volumes=["a", "b"], group_type="consistency")
    env.client.post("/group-snapshots", json={"name": "gs", "group": "g"})
    [(method, msg)] = env.casts
    assert method == "create_group_snapshot" and msg["guests"] == [] and len(msg["members"]) == 2


def test_a_group_snapshot_being_taken_is_not_deleted(env):
    _group(env, volumes=["a", "b"])
    gs = env.client.post("/group-snapshots", json={"name": "gs", "group": "g"}).json()
    env.update(env.svc.Snapshot, gs["snapshots"][0], status="available", path="/dev/vg/s")
    r = env.client.delete(f"/group-snapshots/{gs['id']}")
    assert r.status_code == 409 and "creating" in r.json()["detail"]
    assert env.row(env.svc.GroupSnapshot, gs["id"]) is not None


def test_a_group_snapshot_of_another_project_is_not_found(env):
    _group(env, volumes=["a"])
    gs = env.client.post("/group-snapshots", json={"name": "gs", "group": "g"}).json()
    env.as_(OTHER)
    assert env.client.get(f"/group-snapshots/{gs['id']}").status_code == 404
    assert env.client.delete(f"/group-snapshots/{gs['id']}").status_code == 404
    assert env.client.post("/group-snapshots", json={"name": "x", "group": gs["group_id"]}).status_code == 404


# ── groups from a group snapshot or from another group ─────────────────────────

def test_a_group_from_a_group_snapshot_restores_every_member_into_it(env):
    _group(env, volumes=["a", "b"])
    gs = env.client.post("/group-snapshots", json={"name": "gs", "group": "g"}).json()
    r = env.client.post("/groups", json={"name": "copy", "group_snapshot": "gs"})
    assert r.status_code == 409   # its snapshots are not made yet
    for sid in gs["snapshots"]:
        env.update(env.svc.Snapshot, sid, status="available", path=f"/dev/vg/{sid}")
    env.casts.clear()
    r = env.client.post("/groups", json={"name": "copy", "group_snapshot": "gs"})
    assert r.status_code == 202, r.text
    copy = r.json()
    assert copy["status"] == "creating" and copy["volume_types"] == ["gp2"] and len(copy["volumes"]) == 2
    made = [p for m, p in env.casts if m == "create_volume"]
    assert sorted(p["snapshot_id"] for p in made) == sorted(gs["snapshots"])
    assert sorted(env.row(env.svc.Volume, v).name for v in copy["volumes"]) == ["copy-a", "copy-b"]
    for vid in copy["volumes"]:
        env.update(env.svc.Volume, vid, status="available")
    assert env.client.get(f"/groups/{copy['id']}").json()["status"] == "available"


def test_a_group_from_another_group_clones_its_volumes(env):
    _group(env, volumes=["a", "b"])
    r = env.client.post("/groups", json={"name": "copy", "source_group": "g"})
    assert r.status_code == 202, r.text
    made = [p for m, p in env.casts if m == "create_volume"]
    assert sorted(p["source_volume_id"] for p in made) == ["v1", "v2"]
    env.update(env.svc.Volume, r.json()["volumes"][0], status="error", error_message="disk full")
    body = env.client.get(f"/groups/{r.json()['id']}").json()
    assert body["status"] == "error" and "disk full" in body["error_message"]


def test_a_group_with_an_attached_volume_cannot_be_cloned(env):
    _group(env, volumes=["a", "d"])
    r = env.client.post("/groups", json={"name": "copy", "source_group": "g"})
    assert r.status_code == 409
    assert [m for m, _ in env.casts if m == "create_volume"] == []
    assert env.client.get("/groups").json()["groups"][0]["name"] == "g"
    assert len(env.client.get("/groups").json()["groups"]) == 1


def test_a_name_a_copy_would_take_is_refused_before_anything_is_made(env):
    _group(env, volumes=["a"])
    with env.svc.SessionLocal() as s:
        s.add(env.svc.Volume(id="v9", name="copy-a", size_gb=1, status="available", backend="lvm", project_id="p1"))
        s.commit()
    assert env.client.post("/groups", json={"name": "copy", "source_group": "g"}).status_code == 409
    assert len(env.client.get("/groups").json()["groups"]) == 1
