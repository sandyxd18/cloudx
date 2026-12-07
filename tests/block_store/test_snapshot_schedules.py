"""A snapshot schedule takes real snapshots through the storage worker, once per interval however many block-store-api instances
run, and its retention removes only snapshots it took itself."""
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from tests.stack import fresh_service


@pytest.fixture
def svc(monkeypatch, tmp_path):
    svc = fresh_service("block_store", monkeypatch, tmp_path)
    from shared.auth_middleware import require_auth
    svc.app.dependency_overrides[require_auth] = lambda: {"project_id": "p1", "role": "admin"}
    svc.casts = []
    monkeypatch.setattr(svc.clients, "cast_to_worker", lambda method, payload: svc.casts.append((method, payload)))
    svc.sch = {}
    for vid in ("v1", "v2"):
        with svc.SessionLocal() as db:
            db.add(svc.Volume(id=vid, name=f"data-{vid}", project_id="p1", size_gb=10, status="available", backend="lvm", path=f"/dev/vg/{vid}"))
            db.commit()
    r = TestClient(svc.app).post("/volumes/v1/schedules", json={"interval_seconds": 3600, "retention_count": 2})
    assert r.status_code == 201
    svc.sch = r.json()["id"]
    return svc


def change(svc, model, key, **fields):
    with svc.SessionLocal() as db:
        row = db.get(model, key)
        for k, v in fields.items():
            setattr(row, k, v)
        db.commit()


def snaps(svc, vid="v1"):
    with svc.SessionLocal() as db:
        return db.query(svc.Snapshot).filter_by(volume_id=vid).order_by(svc.Snapshot.created_at).all()


def add(svc, name, status="available", age=0, schedule=None):
    with svc.SessionLocal() as db:
        db.add(svc.Snapshot(id=name, name=name, volume_id="v1", size_gb=10, status=status, path=f"/dev/vg/{name}", backend="lvm",
                            schedule_id=schedule, created_at=datetime.utcnow() - timedelta(hours=age)))
        db.commit()


def deleted(svc):
    return sorted(p["snapshot_id"] for m, p in svc.casts if m == "delete_snapshot")


def wait_until_due(svc):
    change(svc, svc.VolumeSnapshotSchedule, svc.sch, last_run_at=datetime.utcnow())


def test_a_due_schedule_asks_the_worker_for_a_snapshot(svc):
    svc._run_snapshot_schedules()
    [snap] = snaps(svc)
    assert snap.status == "creating" and snap.schedule_id == svc.sch and snap.backend == "lvm"   # available only when the worker says so
    [(method, payload)] = svc.casts
    assert method == "create_snapshot" and payload["snapshot_id"] == snap.id and payload["volume_path"] == "/dev/vg/v1"


def test_it_is_not_due_again_before_the_interval(svc):
    svc._run_snapshot_schedules()
    svc._run_snapshot_schedules()
    assert len(snaps(svc)) == 1


def test_of_several_instances_only_one_takes_the_snapshot(svc):
    old = datetime.utcnow() - timedelta(hours=2)
    change(svc, svc.VolumeSnapshotSchedule, svc.sch, last_run_at=old)
    from importlib import import_module
    schedules = import_module(svc._run_snapshot_schedules.__module__)
    with svc.SessionLocal() as a, svc.SessionLocal() as b:
        sa, sb = a.get(svc.VolumeSnapshotSchedule, svc.sch), b.get(svc.VolumeSnapshotSchedule, svc.sch)   # both read it as due
        assert sa.last_run_at == sb.last_run_at
        b.rollback()
        assert schedules._claim(a, svc.sch, old, datetime.utcnow()) is True
        assert schedules._claim(b, svc.sch, old, datetime.utcnow()) is False


def test_a_snapshot_still_being_made_is_waited_for(svc):
    add(svc, "s-old", status="creating", age=2, schedule=svc.sch)
    svc._run_snapshot_schedules()
    assert len(snaps(svc)) == 1


def test_a_snapshot_lost_while_being_made_does_not_stop_the_schedule_for_ever(svc):
    add(svc, "s-lost", status="creating", age=30, schedule=svc.sch)
    svc._run_snapshot_schedules()
    assert len(snaps(svc)) == 2


@pytest.mark.parametrize("status", ["migrating", "creating", "error", "deleting"])
def test_a_volume_that_cannot_be_snapshotted_now_stays_due(svc, status):
    change(svc, svc.Volume, "v1", status=status)
    svc._run_snapshot_schedules()
    assert not snaps(svc)
    change(svc, svc.Volume, "v1", status="in-use")
    svc._run_snapshot_schedules()
    assert len(snaps(svc)) == 1


def test_retention_deletes_the_oldest_on_the_storage_too(svc):
    wait_until_due(svc)
    for name, age in (("a", 3), ("b", 2), ("c", 1)):
        add(svc, name, age=age, schedule=svc.sch)
    svc._run_snapshot_schedules()
    svc._run_snapshot_schedules()   # the next round does not ask again
    assert deleted(svc) == ["a"]
    assert {s.id: s.status for s in snaps(svc)} == {"a": "deleting", "b": "available", "c": "available"}


def test_retention_never_touches_a_manual_snapshot(svc):
    wait_until_due(svc)
    for name, age in (("manual", 9), ("auto-snap-mine", 8)):
        add(svc, name, age=age)
    for name, age in (("a", 3), ("b", 2)):
        add(svc, name, age=age, schedule=svc.sch)
    svc._run_snapshot_schedules()
    assert deleted(svc) == []


def test_a_snapshot_that_is_not_ready_does_not_push_out_a_good_one(svc):
    wait_until_due(svc)
    add(svc, "a", age=3, schedule=svc.sch)
    add(svc, "b", age=2, schedule=svc.sch)
    add(svc, "new", status="creating", schedule=svc.sch)
    add(svc, "bad", status="error", schedule=svc.sch)
    svc._run_snapshot_schedules()
    assert deleted(svc) == []


def test_a_failed_snapshot_is_removed_once_a_later_one_worked(svc):
    wait_until_due(svc)
    add(svc, "bad", status="error", age=3, schedule=svc.sch)
    add(svc, "good", age=1, schedule=svc.sch)
    svc._run_snapshot_schedules()
    assert deleted(svc) == ["bad"]


def test_one_schedule_that_fails_does_not_stop_the_others(svc, monkeypatch):
    TestClient(svc.app).post("/volumes/v2/schedules", json={"interval_seconds": 3600, "retention_count": 2})

    def cast(method, payload):
        if payload["volume_id"] == "v1":
            raise RuntimeError("broker gone")
    monkeypatch.setattr(svc.clients, "cast_to_worker", cast)
    svc._run_snapshot_schedules()
    assert [s.status for s in snaps(svc)] == ["error"] and [s.status for s in snaps(svc, "v2")] == ["creating"]
