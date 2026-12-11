"""Volume replication (M2 part 5) through the API: a replica on the LVM of another node, on Ceph or on NFS; syncs sent to
the worker that can read the source; failover of a detached volume that moves it to the replica's backend and type; the
sync schedule; deleting a volume takes its replica along.

The routes are driven through a TestClient with the real auth dependencies; the worker casts are captured."""
import json
from datetime import datetime, timedelta

import pytest
import requests
from fastapi.testclient import TestClient
from shared.auth_middleware import require_auth
from tests.stack import fresh_service

OWNER = {"project_id": "p1", "role": "member", "roles": ["member"], "sub": "u-owner", "scope_type": "project"}
OTHER = {"project_id": "p2", "role": "member", "roles": ["member"], "sub": "u-other", "scope_type": "project"}


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("INTERNAL_TOKEN", "s3cret")
    monkeypatch.setenv("REVOCATION_CHECK", "false")
    monkeypatch.setenv("STORAGE_LVM_DRIVER", "true")
    monkeypatch.setenv("STORAGE_CEPH_RBD_DRIVER", "true")
    monkeypatch.setenv("STORAGE_NFS_DRIVER", "true")
    monkeypatch.setenv("BLOCK_STORE_LVM_HOSTS", "node-1,node-2")
    svc = fresh_service("block_store", monkeypatch, tmp_path)
    who = dict(OWNER)
    svc.app.dependency_overrides[require_auth] = lambda: dict(who)
    casts = []

    def no_auth_api(url, **kw):
        raise requests.ConnectionError("auth-api is not part of this test")

    monkeypatch.setattr(requests, "get", no_auth_api)
    monkeypatch.setattr(svc.clients, "cast_to_worker", lambda method, payload: casts.append((method, payload)))
    monkeypatch.setattr(svc.clients, "_rpc", type("Rpc", (), {"publish_event": lambda *a, **k: None})())
    with svc.SessionLocal() as db:
        for name, backend in (("gp2", "lvm"), ("ceph-rbd", "ceph"), ("nfs-test", "nfs")):
            db.add(svc.VolumeType(name=name, backend=backend))
        rows = (("v-lvm", "lvm", "gp2", "node-1", "available"), ("v-ceph", "ceph", "ceph-rbd", None, "available"),
                ("v-nfs", "nfs", "nfs-test", None, "available"), ("v-used", "lvm", "gp2", "node-1", "in-use"))
        for vid, backend, vtype, host, status in rows:
            path = {"lvm": f"/dev/vg-cloudx/vol-{vid}", "ceph": f"rbd:volumes/vol-{vid}",
                    "nfs": f"/var/lib/cloudx/volumes/vol-{vid}.qcow2"}[backend]
            db.add(svc.Volume(id=vid, name=vid, size_gb=1, status=status, path=path, backend=backend, volume_type=vtype,
                              host=host, project_id="p1", attached_to_server_id="srv-1" if status == "in-use" else None))
        db.commit()

    def as_(identity):
        who.clear()
        who.update(identity)

    def row(rid):
        with svc.SessionLocal() as s:
            obj = s.get(svc.Volume, rid)
            if obj is not None:
                s.expunge(obj)
            return obj

    def set_(rid, **fields):
        with svc.SessionLocal() as s:
            obj = s.get(svc.Volume, rid)
            for k, v in fields.items():
                setattr(obj, k, v)
            s.commit()

    return type("Env", (), {"svc": svc, "c": TestClient(svc.app), "casts": casts, "as_": staticmethod(as_),
                            "row": staticmethod(row), "set": staticmethod(set_)})


def enable(env, vid, **body):
    return env.c.post(f"/volumes/{vid}/enable-replication", json=body)


def synced(env, vid, target="node-2", target_type="gp2", **more):
    env.set(vid, **{"replication_status": "synced", "replication_target": target, "replication_target_type": target_type,
                    "last_replicated_at": datetime.utcnow(), **more})


# ── enable ────────────────────────────────────────────────────────────────────

def test_lvm_to_the_lvm_of_another_node_starts_a_full_sync_on_the_source_node(env):
    r = enable(env, "v-lvm", target="node-2")
    assert r.status_code == 200, r.text
    v = env.row("v-lvm")
    assert (v.replication_status, v.replication_target, v.replication_target_type) == ("replicating", "node-2", "gp2")
    assert v.replication_started_at is not None
    method, msg = env.casts[-1]
    assert method == "replica_sync" and msg["host"] == "node-1" and msg["full"] is True
    assert msg["source"] == {"backend": "lvm", "host": "node-1", "path": "/dev/vg-cloudx/vol-v-lvm"}
    assert msg["target"] == {"backend": "lvm", "host": "node-2"}


def test_lvm_to_ceph_and_nfs_are_synced_by_the_source_node(env):
    assert enable(env, "v-lvm", target_type="ceph-rbd").status_code == 200
    method, msg = env.casts[-1]
    assert (msg["host"], msg["target"]) == ("node-1", {"backend": "ceph", "host": None})
    assert env.row("v-lvm").replication_target is None
    env.set("v-lvm", replication_status="disabled", replication_target_type=None)
    assert enable(env, "v-lvm", target_type="nfs-test").status_code == 200
    assert env.casts[-1][1]["target"] == {"backend": "nfs", "host": None}


def test_ceph_to_lvm_is_synced_by_the_target_node(env):
    assert enable(env, "v-ceph", target="node-2", target_type="gp2").status_code == 200
    method, msg = env.casts[-1]
    assert msg["host"] == "node-2" and msg["source"]["backend"] == "ceph"


@pytest.mark.parametrize("vid, body, code, words", [
    ("v-lvm", {"target": "node-1"}, 400, "same"),
    ("v-lvm", {"target": "node-9"}, 400, "not an LVM storage node"),
    ("v-lvm", {}, 400, "node"),
    ("v-lvm", {"target": "node-2", "target_type": "ceph-rbd"}, 400, "only for an LVM target"),
    ("v-ceph", {"target_type": "ceph-rbd"}, 400, "same"),
    ("v-lvm", {"target_type": "nope"}, 400, "not found"),
    ("v-nfs", {"target_type": "gp2", "target": "node-2"}, 409, "NFS"),
    ("v-used", {"target": "node-2", "interval": 2}, 422, ""),
])
def test_targets_that_are_refused(env, vid, body, code, words):
    r = enable(env, vid, **body)
    assert r.status_code == code, r.text
    assert words in r.text
    assert env.casts == []


def test_an_encrypted_volume_goes_to_lvm_or_ceph_but_not_to_nfs(env):
    env.set("v-lvm", encryption_key_id="key-1")
    r = enable(env, "v-lvm", target_type="nfs-test")
    assert r.status_code == 409 and "encrypted" in r.text
    assert enable(env, "v-lvm", target_type="ceph-rbd").status_code == 200


def test_a_group_member_only_goes_to_a_type_its_group_allows(env):
    with env.svc.SessionLocal() as db:
        db.add(env.svc.GroupType(id="t-def", name="default", specs=json.dumps({"consistent_snapshot": False})))
        db.add(env.svc.VolumeGroup(id="g1", name="g", project_id="p1", group_type_id="t-def", status="available",
                                   volume_types=json.dumps(["gp2"])))
        db.commit()
    env.set("v-lvm", group_id="g1")
    r = enable(env, "v-lvm", target_type="ceph-rbd")
    assert r.status_code == 409 and "group" in r.text
    assert enable(env, "v-lvm", target="node-2").status_code == 200


def test_enable_twice_is_refused(env):
    assert enable(env, "v-lvm", target="node-2").status_code == 200
    assert enable(env, "v-lvm", target="node-2").status_code == 409


def test_an_attached_volume_can_be_replicated(env):
    assert enable(env, "v-used", target="node-2", interval=15).status_code == 200
    v = env.row("v-used")
    assert v.replication_interval == 15 and v.replication_next_at > datetime.utcnow() + timedelta(minutes=14)


def test_another_project_does_not_see_the_volume(env):
    env.as_(OTHER)
    assert enable(env, "v-lvm", target="node-2").status_code == 404


# ── sync ──────────────────────────────────────────────────────────────────────

def test_sync_sends_only_what_changed_unless_full(env):
    synced(env, "v-lvm")
    assert env.c.post("/volumes/v-lvm/sync-replication").status_code == 200
    assert env.casts[-1][1]["full"] is False and env.row("v-lvm").replication_status == "replicating"
    env.set("v-lvm", replication_status="error")
    assert env.c.post("/volumes/v-lvm/sync-replication", json={"full": True}).status_code == 200
    assert env.casts[-1][1]["full"] is True


def test_a_second_sync_waits_for_the_running_one(env):
    synced(env, "v-lvm", replication_status="replicating", replication_started_at=datetime.utcnow())
    r = env.c.post("/volumes/v-lvm/sync-replication")
    assert r.status_code == 409 and "running" in r.text
    env.set("v-lvm", replication_started_at=datetime.utcnow() - timedelta(days=2))   # taken for lost
    assert env.c.post("/volumes/v-lvm/sync-replication").status_code == 200


def test_sync_without_replication_is_refused(env):
    assert env.c.post("/volumes/v-lvm/sync-replication").status_code == 400


def test_the_interval_can_be_set_and_removed(env):
    synced(env, "v-lvm")
    assert env.c.post("/volumes/v-lvm/set-replication", json={"interval": 30}).status_code == 200
    assert env.row("v-lvm").replication_interval == 30
    assert env.c.post("/volumes/v-lvm/set-replication", json={"interval": None}).status_code == 200
    v = env.row("v-lvm")
    assert v.replication_interval is None and v.replication_next_at is None
    assert env.c.post("/volumes/v-ceph/set-replication", json={"interval": 30}).status_code == 400


# ── failover ──────────────────────────────────────────────────────────────────

def test_failover_of_a_synced_replica(env):
    synced(env, "v-lvm")
    r = env.c.post("/volumes/v-lvm/failover")
    assert r.status_code == 202, r.text
    v = env.row("v-lvm")
    assert (v.status, v.replication_status) == ("migrating", "failing-over")
    method, msg = env.casts[-1]
    assert method == "replica_promote" and msg["host"] == "node-2" and msg["rollback"] is False
    assert msg["target"] == {"backend": "lvm", "host": "node-2", "type": "gp2"}
    assert msg["old"] == {"backend": "lvm", "host": "node-1", "path": "/dev/vg-cloudx/vol-v-lvm"}


def test_failover_of_an_attached_volume_is_refused_even_with_force(env):
    synced(env, "v-used")
    for url in ("/volumes/v-used/failover", "/volumes/v-used/failover?force=true"):
        r = env.c.post(url)
        assert r.status_code == 409 and "detach" in r.text


def test_failover_after_a_failed_sync_needs_force_and_rolls_back(env):
    synced(env, "v-lvm", target=None, target_type="ceph-rbd")
    env.set("v-lvm", replication_status="error")
    assert env.c.post("/volumes/v-lvm/failover").status_code == 409
    assert env.c.post("/volumes/v-lvm/failover?force=true").status_code == 202
    method, msg = env.casts[-1]
    assert msg["rollback"] is True and msg["host"] is None and msg["target"]["backend"] == "ceph"


def test_an_nfs_replica_has_no_safe_point_to_go_back_to(env):
    synced(env, "v-lvm", target=None, target_type="nfs-test", replication_status="error")
    r = env.c.post("/volumes/v-lvm/failover?force=true")
    assert r.status_code == 409 and "NFS" in r.text
    env.set("v-lvm", replication_status="synced")
    assert env.c.post("/volumes/v-lvm/failover").status_code == 202


def test_failover_before_any_good_sync_is_refused(env):
    synced(env, "v-lvm", replication_status="error", last_replicated_at=None)
    r = env.c.post("/volumes/v-lvm/failover?force=true")
    assert r.status_code == 409 and "never" in r.text


# ── disable, delete ───────────────────────────────────────────────────────────

def test_disable_deletes_the_replica_where_it_is(env):
    synced(env, "v-lvm", replication_interval=10, replication_next_at=datetime.utcnow())
    assert env.c.post("/volumes/v-lvm/disable-replication").status_code == 200
    method, msg = env.casts[-1]
    assert method == "replica_delete" and msg["host"] == "node-2" and msg["target"]["backend"] == "lvm"
    v = env.row("v-lvm")
    assert (v.replication_status, v.replication_target, v.replication_target_type, v.replication_interval) == \
        ("disabled", None, None, None)


def test_disable_waits_for_a_running_sync(env):
    synced(env, "v-lvm", replication_status="replicating", replication_started_at=datetime.utcnow())
    assert env.c.post("/volumes/v-lvm/disable-replication").status_code == 409


def test_deleting_a_volume_deletes_its_replica(env):
    synced(env, "v-lvm", target=None, target_type="ceph-rbd")
    assert env.c.delete("/volumes/v-lvm").status_code in (200, 202)
    methods = [m for m, _ in env.casts]
    assert "replica_delete" in methods and "delete_volume" in methods
    msg = dict(env.casts)["replica_delete"]
    assert msg["target"] == {"backend": "ceph", "host": None} and msg["host"] is None


def test_a_volume_is_not_deleted_during_a_sync(env):
    synced(env, "v-lvm", replication_status="replicating", replication_started_at=datetime.utcnow())
    r = env.c.delete("/volumes/v-lvm")
    assert r.status_code == 409 and "replication" in r.text


def test_the_volume_shows_its_replication(env):
    synced(env, "v-lvm", replication_interval=10, last_replication_bytes=8388608, replication_error=None)
    body = env.c.get("/volumes/v-lvm").json()
    assert body["replication_target_type"] == "gp2" and body["replication_interval"] == 10
    assert body["last_replication_bytes"] == 8388608 and "replication_next_at" in body and "replication_error" in body


# ── schedule ──────────────────────────────────────────────────────────────────

def test_a_due_replication_is_synced_once(env):
    synced(env, "v-lvm", replication_interval=10, replication_next_at=datetime.utcnow() - timedelta(minutes=1))
    schedules = env.svc.schedules
    schedules._run_replication_schedules()
    schedules._run_replication_schedules()
    syncs = [m for m, _ in env.casts if m == "replica_sync"]
    assert len(syncs) == 1
    v = env.row("v-lvm")
    assert v.replication_status == "replicating" and v.replication_next_at > datetime.utcnow() + timedelta(minutes=9)


def test_a_replication_not_due_or_running_is_left_alone(env):
    synced(env, "v-lvm", replication_interval=10, replication_next_at=datetime.utcnow() + timedelta(minutes=5))
    synced(env, "v-ceph", target="node-2", replication_interval=10, replication_status="replicating",
           replication_started_at=datetime.utcnow(), replication_next_at=datetime.utcnow() - timedelta(minutes=1))
    env.svc.schedules._run_replication_schedules()
    assert env.casts == []
