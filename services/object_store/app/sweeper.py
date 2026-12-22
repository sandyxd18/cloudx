"""Removes what expired, carries out the lifecycle rules of buckets and deletes from the backends what nobody holds any more. Runs as a thread of the API; with several
controllers one of them works at a time."""
import json
import logging
import os
import threading
import time
from datetime import timedelta

from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from .db import SessionLocal, engine
from .listing import after
from .models import Bucket, BucketType, Garbage, ObjectMeta, ObjectVersion, Upload, now
from .storage import abort_upload, driver_of, find_object, lock_bucket, remove_object, remove_version

log = logging.getLogger("object-store-sweeper")

INTERVAL = float(os.getenv("OBJECT_STORE_SWEEP_INTERVAL", "60"))
LOCK = 724010
BATCH = 500
LIFECYCLE_EVERY = timedelta(hours=1)
UPLOAD_KEPT = timedelta(days=7)        # an upload that is not completed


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


def _each(db: Session, model, order, where: list, act) -> None:
    """Call act(bucket, row) for every row, each in a transaction of its own with the bucket locked. The row still meets `where` then."""
    last = None
    while True:
        rows = db.execute(select(order, model.bucket_id).where(*where, *([order > last] if last is not None else [])).order_by(order).limit(BATCH)).all()
        db.commit()
        for i, bucket_id in rows:
            b = lock_bucket(db, bucket_id)
            row = db.scalars(select(model).where(order == i, *where).execution_options(populate_existing=True)).first() if b else None
            if row:
                act(b, row)
            db.commit()
        if len(rows) < BATCH:
            return
        last = rows[-1][0]


def remove_stale_uploads(db: Session) -> None:
    _each(db, Upload, Upload.id, [Upload.created_at <= now() - UPLOAD_KEPT], lambda b, up: abort_upload(db, b, up))


def _carry_out(db: Session, bucket_id: str, rule: dict) -> None:
    def due(model, column, days: int) -> list:
        end = after(rule["prefix"])
        return [model.bucket_id == bucket_id, model.key >= rule["prefix"], column <= now() - timedelta(days=days)] + ([model.key < end] if end is not None else [])

    def old_version(b: Bucket, v: ObjectVersion) -> None:
        # a marker that still hides something stays; it goes with the last version it hides
        if not v.is_marker or find_object(db, b, v.key):
            remove_version(db, b, v, restore=False)

    if rule.get("expire_days"):
        _each(db, ObjectMeta, ObjectMeta.id, due(ObjectMeta, ObjectMeta.created_at, rule["expire_days"]), lambda b, obj: remove_object(db, b, obj))
    if rule.get("old_version_days"):
        _each(db, ObjectVersion, ObjectVersion.seq, due(ObjectVersion, ObjectVersion.retired_at, rule["old_version_days"]), old_version)
    if rule.get("abort_upload_days"):
        _each(db, Upload, Upload.id, due(Upload, Upload.created_at, rule["abort_upload_days"]), lambda b, up: abort_upload(db, b, up))


def apply_lifecycle(db: Session) -> None:
    """The rules of every bucket, once an hour, and at the next turn after they were changed."""
    buckets = db.execute(select(Bucket.id, Bucket.lifecycle_json).where(
        Bucket.lifecycle_json.is_not(None), or_(Bucket.lifecycle_at.is_(None), Bucket.lifecycle_at <= now() - LIFECYCLE_EVERY)).order_by(Bucket.id)).all()
    db.commit()
    for bucket_id, rules in buckets:
        try:
            for rule in json.loads(rules):
                _carry_out(db, bucket_id, rule)
        except Exception:
            db.rollback()
            log.exception("lifecycle rules of bucket %s failed; next try in an hour", bucket_id)
        b = lock_bucket(db, bucket_id)
        if b and b.lifecycle_json == rules:   # else they were changed meanwhile
            b.lifecycle_at = now()
        db.commit()


def sweep_once() -> None:
    with engine.connect() as lock:
        if engine.dialect.name == "postgresql" and not lock.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK}):
            return   # another worker or controller is at it
        lock.commit()
        try:
            with SessionLocal() as db:
                while remove_expired(db) == BATCH:
                    pass
                apply_lifecycle(db)
                remove_stale_uploads(db)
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
