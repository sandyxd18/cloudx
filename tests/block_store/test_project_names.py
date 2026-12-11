"""Names of volumes, snapshots, groups and group snapshots are unique per project, not across the cloud.

A name is looked up among what the caller may see: the caller's own project first, then the rest it may see; two
candidates left -> 409 (use the id). A name already used in the same project is a 409; in another project it is free.
"""
import json

import pytest
import requests
from fastapi.testclient import TestClient
from shared.auth_middleware import require_auth
from tests.stack import fresh_service

TOKEN = "s3cret"
P1 = {"project_id": "p1", "role": "member", "roles": ["member"], "sub": "u1", "scope_type": "project"}
P2 = {"project_id": "p2", "role": "member", "roles": ["member"], "sub": "u2", "scope_type": "project"}
P3 = {"project_id": "p3", "role": "member", "roles": ["member"], "sub": "u3", "scope_type": "project"}
DOMAIN_ADMIN = {"project_id": "p9", "role": "member", "roles": ["member"], "sub": "u-da", "scope_type": "project",
                "domain_admin": True, "domain_id": "d1"}
ADMIN = {"project_id": "admin", "role": "admin", "roles": ["admin"], "sub": "u-admin", "scope_type": "project"}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("INTERNAL_TOKEN", TOKEN)
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    monkeypatch.setenv("STORAGE_LVM_DRIVER", "true")
    monkeypatch.setattr("shared.domain.domain_projects", lambda d: ["p1"] if d == "d1" else [])
    svc = fresh_service("block_store", monkeypatch, tmp_path)
    who = {}
    svc.app.dependency_overrides[require_auth] = lambda: dict(who)
    casts = []

    def no_auth_api(url, **kw):
        raise requests.ConnectionError("auth-api is not part of this test")

    monkeypatch.setattr(requests, "get", no_auth_api)
    monkeypatch.setattr(svc.clients, "cast_to_worker", lambda method, payload: casts.append((method, payload)))
    monkeypatch.setattr(svc.clients, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    with svc.SessionLocal() as db:
        db.add(svc.VolumeType(id="t1", name="std", backend="lvm"))
        for vid, name, project in (("v1", "data", "p1"), ("v2", "data", "p2"), ("v3", "solo", "p2")):
            db.add(svc.Volume(id=vid, name=name, size_gb=1, status="available", path=f"/dev/vg/{vid}", backend="lvm",
                              project_id=project, volume_type="std"))
        db.add(svc.Snapshot(id="s1", name="snap", volume_id="v1", size_gb=1, status="available", project_id="p1"))
        db.add(svc.Snapshot(id="s2", name="snap", volume_id="v2", size_gb=1, status="available", project_id="p2"))
        db.add(svc.GroupType(id="t-con", name="consistency", specs=json.dumps({"consistent_snapshot": True})))
        for gid, project, vid in (("g1", "p1", "v1"), ("g2", "p2", "v2")):
            db.add(svc.VolumeGroup(id=gid, name="grp", status="available", project_id=project, group_type_id="t-con",
                                   volume_types=json.dumps(["std"])))
            db.flush()
            db.get(svc.Volume, vid).group_id = gid
        db.add(svc.GroupSnapshot(id="c1", name="cgs", group_id="g1", status="available", project_id="p1"))
        db.add(svc.GroupSnapshot(id="c2", name="cgs", group_id="g2", status="available", project_id="p2"))
        db.commit()

    def as_(identity):
        who.clear()
        who.update(identity)

    as_(P1)
    return type("Env", (), {"svc": svc, "client": TestClient(svc.app), "casts": casts, "as_": staticmethod(as_)})


INTERNAL = {"X-Internal-Token": TOKEN}


# ── the schema ──

def test_two_projects_may_use_the_same_name_but_one_project_may_not(env):
    from sqlalchemy.exc import IntegrityError

    svc = env.svc
    rows = [lambda: svc.Volume(id="vz", name="data", size_gb=1, project_id="p1"),
            lambda: svc.Snapshot(id="sz", name="snap", volume_id="v1", size_gb=1, project_id="p1"),
            lambda: svc.VolumeGroup(id="gz", name="grp", project_id="p1", group_type_id="t-con"),
            lambda: svc.GroupSnapshot(id="cz", name="cgs", group_id="g1", project_id="p1")]
    for make in rows:
        with svc.SessionLocal() as db:
            db.add(make())
            with pytest.raises(IntegrityError):
                db.commit()


# ── looking a name up ──

@pytest.mark.parametrize("path,mine,theirs", [
    ("/volumes/data", "v1", "v2"), ("/snapshots/snap", "s1", "s2"),
    ("/consistencygroups/grp", "g1", "g2"), ("/cgsnapshots/cgs", "c1", "c2"),
])
def test_each_project_finds_its_own_object_by_name(env, path, mine, theirs):
    r = env.client.get(path)
    assert r.status_code == 200 and r.json()["id"] == mine, r.text
    env.as_(P2)
    r = env.client.get(path)
    assert r.status_code == 200 and r.json()["id"] == theirs, r.text


def test_a_name_used_only_elsewhere_is_not_found(env):
    assert env.client.get("/volumes/solo").status_code == 404
    env.as_(P3)
    assert env.client.get("/volumes/data").status_code == 404


@pytest.mark.parametrize("path", ["/volumes/data", "/snapshots/snap", "/consistencygroups/grp", "/cgsnapshots/cgs"])
def test_an_admin_gets_a_409_for_a_name_of_several_projects_and_uses_the_id(env, path):
    env.as_(ADMIN)
    r = env.client.get(path)
    assert r.status_code == 409 and "id" in r.json()["detail"], r.text


def test_an_admin_finds_a_name_used_once_and_any_id(env):
    env.as_(ADMIN)
    assert env.client.get("/volumes/solo").json()["id"] == "v3"
    assert env.client.get("/volumes/v2").json()["id"] == "v2"


def test_a_domain_admin_sees_the_name_in_its_domain_only(env):
    env.as_(DOMAIN_ADMIN)
    r = env.client.get("/volumes/data")
    assert r.status_code == 200 and r.json()["id"] == "v1"


def test_an_internal_caller_without_a_user_gets_a_409_for_an_ambiguous_name(env):
    r = env.client.get("/internal/volumes/data", headers=INTERNAL)
    assert r.status_code == 409
    assert env.client.get("/internal/volumes/solo", headers=INTERNAL).json()["id"] == "v3"
    assert env.client.get("/internal/volumes/v1", headers=INTERNAL).json()["id"] == "v1"


# ── creating with a name ──

def create_volume(env, name):
    return env.client.post("/volumes", json={"name": name, "size_gb": 1, "volume_type": "std"})


def test_a_volume_name_is_refused_in_the_same_project_only(env):
    assert create_volume(env, "data").status_code == 409
    env.as_(P3)
    r = create_volume(env, "data")
    assert r.status_code == 201, r.text
    assert create_volume(env, "v1").status_code == 201   # an id of another volume is just a name


def test_a_snapshot_name_is_refused_in_the_same_project_only(env):
    assert env.client.post("/volumes/data/snapshots", json={"name": "snap"}).status_code == 409
    env.as_(P2)
    r = env.client.post("/volumes/solo/snapshots", json={"name": "fresh"})
    assert r.status_code == 201, r.text
    with env.svc.SessionLocal() as db:
        snap = db.query(env.svc.Snapshot).filter_by(name="fresh").one()
        assert snap.volume_id == "v3" and snap.project_id == "p2"


def test_a_snapshot_of_a_name_is_taken_of_the_callers_volume(env):
    env.as_(P2)
    assert env.client.post("/volumes/data/snapshots", json={"name": "of-data"}).status_code == 201
    with env.svc.SessionLocal() as db:
        assert db.query(env.svc.Snapshot).filter_by(name="of-data").one().volume_id == "v2"


def test_group_names_are_per_project_and_volume_names_resolve_in_the_callers_project(env):
    assert env.client.post("/consistencygroups", json={"name": "grp"}).status_code == 409
    env.as_(P2)
    r = env.client.post("/consistencygroups", json={"name": "grp2", "volume_ids": ["solo"]})
    assert r.status_code == 201, r.text
    assert r.json()["volume_ids"] == ["v3"]
    assert env.client.post("/cgsnapshots", json={"name": "cgs", "consistency_group_id": "grp"}).status_code == 409


def test_a_failed_scheduled_snapshot_marks_only_its_own_record(env, monkeypatch):
    import uuid

    from services.block_store.app import schedules

    svc = env.svc
    fixed = uuid.UUID("12345678123456781234567812345678")
    monkeypatch.setattr(schedules.uuid, "uuid4", lambda: fixed)
    taken = f"auto-snap-data-{fixed.hex[:8]}"
    with svc.SessionLocal() as db:   # the same name, in another project, on another volume
        db.add(svc.Snapshot(id="s-other", name=taken, volume_id="v2", size_gb=1, status="available", project_id="p2"))
        db.add(svc.VolumeSnapshotSchedule(id="sch1", volume_id="v1", interval_seconds=60, retention_count=2))
        db.commit()

    def fails(db, volume_id, name, **kw):
        db.add(svc.Snapshot(id="s-mine", name=name, volume_id=volume_id, size_gb=1, status="creating", project_id="p1"))
        db.commit()
        raise RuntimeError("worker unreachable")

    monkeypatch.setattr(schedules, "_do_create_snapshot", fails)
    with svc.SessionLocal() as db, pytest.raises(RuntimeError):
        schedules._take_snapshot(db, db.get(svc.VolumeSnapshotSchedule, "sch1"))
    with svc.SessionLocal() as db:
        assert db.get(svc.Snapshot, "s-other").status == "available"
        assert db.get(svc.Snapshot, "s-mine").status == "error"


def test_a_service_looking_up_a_name_for_a_user_gets_that_users_volume(env):
    """What compute does for a boot volume: the internal token plus X-Caller-Claims; the name is resolved as the user."""
    from shared.internal import on_behalf_headers

    env.as_({"anon": True})   # the user-route dependency is not what answers: the real header chain is
    env.svc.app.dependency_overrides.clear()
    for caller, expected in ((P1, "v1"), (P2, "v2")):
        r = env.client.get("/volumes/data", headers=on_behalf_headers(caller))
        assert r.status_code == 200 and r.json()["id"] == expected, r.text
    assert env.client.get("/volumes/data", headers=INTERNAL).status_code == 409   # the service itself: ambiguous
