"""Removes what expired and deletes from the backends what no object holds any more. Runs as a thread of the API; with several
controllers one of them works at a time."""
import logging
import os
import threading
import time
from datetime import timedelta

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from .db import SessionLocal, engine
from .models import BucketType, Garbage, ObjectMeta, now
from .storage import driver_of, lock_bucket, remove_object

log = logging.getLogger("object-store-sweeper")

INTERVAL = float(os.getenv("OBJECT_STORE_SWEEP_INTERVAL", "60"))
LOCK = 724010
BATCH = 500


def collect_garbage(db: Session, ignore_grace: bool = False, bucket_type_id: str | None = None) -> int:
    """Delete one batch from the backends; how many were deleted. What fails is tried again later, after a longer and longer time."""
    where = [Garbage.pending.is_(False) | (Garbage.not_before <= now())]
    if not ignore_grace:
        where.append(Garbage.not_before <= now())
    if bucket_type_id:
        where.append(Garbage.bucket_type_id == bucket_type_id)
    # the content of a bucket goes before the bucket itself
    ids = db.scalars(select(Garbage.id).where(*where).order_by(Garbage.backend_key.is_(None), Garbage.not_before, Garbage.id).limit(BATCH)).all()
    db.commit()
    done = 0
    for i in ids:
        row = db.execute(select(Garbage).where(Garbage.id == i).with_for_update(skip_locked=True)).scalar_one_or_none()
        if row is None:   # an upload has just claimed it
            db.rollback()
            continue
        if row.backend_key is None and db.scalar(select(Garbage.id).where(Garbage.backend_bucket == row.backend_bucket, Garbage.id != i,
                                                                          Garbage.bucket_type_id == row.bucket_type_id).limit(1)):
            db.rollback()
            continue
        try:
            driver = driver_of(db.get(BucketType, row.bucket_type_id))
            if row.backend_key is None:
                driver.delete_bucket(row.backend_bucket)
            else:
                driver.delete_object(row.backend_bucket, row.backend_key)
        except Exception as exc:
            row.attempts += 1
            row.pending, row.last_error = False, str(exc)[:500]
            row.not_before = now() + min(timedelta(minutes=2 ** min(row.attempts, 12)), timedelta(days=1))
            log.warning("cannot delete %s/%s from the backend (attempt %d): %s", row.backend_bucket, row.backend_key or "", row.attempts, exc)
        else:
            db.delete(row)
            done += 1
        db.commit()
    return done


def remove_expired(db: Session) -> int:
    rows = db.execute(select(ObjectMeta.id, ObjectMeta.bucket_id).where(ObjectMeta.expires_at <= now()).limit(BATCH)).all()
    db.commit()
    for object_id, bucket_id in rows:
        b = lock_bucket(db, bucket_id)
        obj = db.get(ObjectMeta, object_id, populate_existing=True) if b else None
        if obj and obj.expires_at and obj.expires_at <= now():   # it may have been replaced meanwhile
            remove_object(db, b, obj)
        db.commit()
    return len(rows)


def sweep_once() -> None:
    with engine.connect() as lock:
        if engine.dialect.name == "postgresql" and not lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK}):
            return   # another worker or controller is at it
        lock.commit()
        try:
            with SessionLocal() as db:
                while remove_expired(db) == BATCH:
                    pass
                while collect_garbage(db) == BATCH:
                    pass
        finally:
            if engine.dialect.name == "postgresql":
                lock.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK})
                lock.commit()


def _loop() -> None:
    while True:
        time.sleep(INTERVAL)
        try:
            sweep_once()
        except Exception:   # a database that is away: try again at the next turn
            log.exception("sweep failed")


def start() -> None:
    if INTERVAL > 0:
        threading.Thread(target=_loop, daemon=True, name="object-store-sweeper").start()
