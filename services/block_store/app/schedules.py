import time
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select, update

from .config import log
from .db import SessionLocal
from .models import Snapshot, Volume, VolumeSnapshotSchedule
from .replicas import start_sync, sync_running
from .service import _do_create_snapshot, start_snapshot_delete

# ── Snapshot schedules: every block-store-api instance runs this loop ──────────

LOST_AFTER = timedelta(days=1)   # a snapshot `creating` for longer is taken for lost: the schedule goes on without it


def _claim(db, schedule_id: str, last_run_at: datetime | None, now: datetime) -> bool:
    """Take this run of the schedule. Of the instances that found it due, the database lets one change the time."""
    table = VolumeSnapshotSchedule
    unchanged = table.last_run_at.is_(None) if last_run_at is None else table.last_run_at == last_run_at
    taken = db.execute(update(table).where(table.id == schedule_id, unchanged).values(last_run_at=now)
                       .execution_options(synchronize_session=False)).rowcount == 1
    db.commit()
    return taken


def _take_snapshot(db, schedule: VolumeSnapshotSchedule) -> None:
    schedule_id, last_run_at, now = schedule.id, schedule.last_run_at, datetime.utcnow()
    if last_run_at and (now - last_run_at).total_seconds() < schedule.interval_seconds:
        return
    volume = db.get(Volume, schedule.volume_id)
    if not volume or volume.status not in ("available", "in-use"):
        return
    if db.scalar(select(Snapshot.id).where(Snapshot.schedule_id == schedule_id, Snapshot.status == "creating",
                                           Snapshot.created_at > now - LOST_AFTER).limit(1)):
        return
    if not _claim(db, schedule_id, last_run_at, now):
        return
    name = f"auto-snap-{(volume.name or volume.id)[:10]}-{uuid.uuid4().hex[:8]}"
    try:
        _do_create_snapshot(db, volume.id, name, schedule_id=schedule_id)
    except Exception:
        db.rollback()   # the record may be there with no worker told to make the snapshot
        db.execute(update(Snapshot).where(Snapshot.name == name, Snapshot.volume_id == volume.id).values(status="error"))
        db.commit()
        raise


def _apply_retention(db, schedule: VolumeSnapshotSchedule) -> None:
    """Delete what the schedule took beyond its count of usable snapshots, and its failed ones that a later one made up for.
    A snapshot somebody took is never touched."""
    volume = db.get(Volume, schedule.volume_id)
    if volume and volume.status == "migrating":   # the end of the move renames what its snapshots depend on
        return
    own = db.scalars(select(Snapshot).where(Snapshot.schedule_id == schedule.id).order_by(Snapshot.created_at.desc())).all()
    usable = [s for s in own if s.status == "available"]
    surplus = usable[schedule.retention_count:]
    if usable:
        surplus += [s for s in own if s.status == "error" and s.created_at < usable[0].created_at]
    for snapshot in surplus:
        start_snapshot_delete(db, snapshot)


def _run_snapshot_schedules():
    with SessionLocal() as db:
        try:
            ids = db.scalars(select(VolumeSnapshotSchedule.id)).all()
        except Exception as exc:
            log.warning("Error reading snapshot schedules: %s", exc)
            return
        for schedule_id in ids:
            for step in (_take_snapshot, _apply_retention):
                try:
                    schedule = db.get(VolumeSnapshotSchedule, schedule_id)
                    if schedule:
                        step(db, schedule)
                except Exception as exc:
                    db.rollback()
                    log.warning("snapshot schedule %s: %s", schedule_id, getattr(exc, "detail", None) or exc)


# ── Replication schedules: a volume with replication_interval syncs when replication_next_at has come ─────────────────

def _claim_sync(db, volume: Volume, now: datetime) -> bool:
    """Take this sync. Of the instances that found it due, the database lets one move the next time on."""
    taken = db.execute(update(Volume).where(Volume.id == volume.id, Volume.replication_next_at == volume.replication_next_at)
                       .values(replication_next_at=now + timedelta(minutes=volume.replication_interval))
                       .execution_options(synchronize_session=False)).rowcount == 1
    db.commit()
    return taken


def _run_replication_schedules():
    now = datetime.utcnow()
    with SessionLocal() as db:
        due = db.scalars(select(Volume).where(Volume.replication_interval.is_not(None),
                                              Volume.replication_next_at <= now,
                                              Volume.replication_status.in_(("synced", "error", "replicating")))).all()
        for volume in due:
            try:
                if sync_running(volume) or volume.status not in ("available", "in-use"):
                    continue
                if _claim_sync(db, volume, now):
                    db.refresh(volume)
                    start_sync(db, volume, full=False)
            except Exception as exc:
                db.rollback()
                log.warning("replication schedule of %s: %s", volume.id, getattr(exc, "detail", None) or exc)


def _snapshot_schedule_loop():
    while True:
        time.sleep(10)
        for run in (_run_snapshot_schedules, _run_replication_schedules):
            try:
                run()
            except Exception as exc:   # a database that is away must not end the thread
                log.warning("%s: %s", run.__name__, exc)
