"""The content of objects: where it is in the backend, how it gets there, and how it is let go.

Every new content has a backend key of its own, so replacing an object never touches what a reader is reading. Before it is uploaded a
Garbage row says that nobody holds it yet; the transaction that writes the object row takes that Garbage row away."""
import functools
import hashlib
import json
import logging
from datetime import timedelta
from typing import BinaryIO

from fastapi import HTTPException
from sqlalchemy import delete, func, insert, literal, select
from sqlalchemy.orm import Session, aliased

from .drivers import ObjectStoreDriver, get_driver
from .models import Bucket, BucketType, Garbage, ObjectMeta, new_id, now

log = logging.getLogger("object-store-api")

MAX_OBJECT = 5 * 1024 ** 3
UPLOAD_TIME = timedelta(hours=24)     # an upload that takes longer is taken for one that died
GRACE = timedelta(seconds=60)         # for a reader that found the old content just before it was replaced
SHARED_KEY = "another bucket of this name already holds this key (both were made before 1.0.26); use a new bucket"
TOO_LARGE = "an object is at most 5 GiB"


@functools.lru_cache(maxsize=32)
def _driver(name: str, config: str) -> ObjectStoreDriver:
    return get_driver(name)(json.loads(config))


def driver_of(bt: BucketType) -> ObjectStoreDriver:
    return _driver(bt.driver, bt.config or "{}")


def driver_for(db: Session, b: Bucket) -> ObjectStoreDriver:
    return driver_of(db.get(BucketType, b.bucket_type_id))


def backend_error(what: str, exc: Exception) -> HTTPException:
    log.error("%s: %s", what, exc)
    return HTTPException(status_code=502, detail="the storage backend failed; the log of object-store-api has the reason")


# ── buckets made before 1.0.26 ───────────────────────────────────────────────

def sharing(db: Session, b: Bucket) -> list[str]:
    """Ids of the other buckets in the same backend bucket: before 1.0.26 buckets of one name shared it, whatever their project."""
    if b.backend_name:
        return []
    return list(db.scalars(select(Bucket.id).where(Bucket.id != b.id, Bucket.name == b.name, Bucket.backend_name.is_(None))))


def held_by_another(db: Session, b: Bucket, obj: ObjectMeta) -> bool:
    if obj.backend_key or not (ids := sharing(db, b)):
        return False
    return db.scalar(select(ObjectMeta.id).where(ObjectMeta.bucket_id.in_(ids), ObjectMeta.key == obj.key, ObjectMeta.backend_key.is_(None)).limit(1)) is not None


# ── letting go of content ────────────────────────────────────────────────────

def _forget(db: Session, b: Bucket, obj: ObjectMeta) -> None:
    """The bucket no longer holds the content of `obj` (its row is changed or deleted by the caller)."""
    b.size_bytes = max(0, b.size_bytes - obj.size)
    b.object_count = max(0, b.object_count - 1)
    if not held_by_another(db, b, obj):
        db.add(Garbage(bucket_type_id=b.bucket_type_id, backend_bucket=b.backend, backend_key=obj.backend_key or obj.key, not_before=now() + GRACE))


def lock_bucket(db: Session, bucket_id: str) -> Bucket | None:
    """The bucket with its row locked: its counters and the rows of its objects change one request at a time."""
    return db.execute(select(Bucket).where(Bucket.id == bucket_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()


def find_object(db: Session, b: Bucket, key: str) -> ObjectMeta | None:
    """The object, also one that has expired and is not removed yet."""
    return db.execute(select(ObjectMeta).where(ObjectMeta.bucket_id == b.id, ObjectMeta.key == key)
                      .execution_options(populate_existing=True)).scalar_one_or_none()


def live(obj: ObjectMeta | None) -> bool:
    return obj is not None and (obj.expires_at is None or obj.expires_at > now())


def remove_object(db: Session, b: Bucket, obj: ObjectMeta) -> None:
    _forget(db, b, obj)
    db.delete(obj)


def remove_bucket(db: Session, b: Bucket) -> None:
    """The bucket's rows go now; its content and the backend bucket become garbage."""
    others = sharing(db, b)
    held = select(func.coalesce(ObjectMeta.backend_key, ObjectMeta.key)).where(ObjectMeta.bucket_id == b.id)
    if others:
        twin = aliased(ObjectMeta)
        held = held.where(ObjectMeta.backend_key.is_not(None) | ~select(twin.id).where(
            twin.bucket_id.in_(others), twin.key == ObjectMeta.key, twin.backend_key.is_(None)).exists())
    row = {"bucket_type_id": b.bucket_type_id, "backend_bucket": b.backend, "pending": False, "not_before": now() + GRACE, "attempts": 0}
    held = held.add_columns(*(literal(v, Garbage.__table__.c[k].type) for k, v in row.items()))
    db.execute(insert(Garbage).from_select(["backend_key", *row], held))
    db.execute(delete(ObjectMeta).where(ObjectMeta.bucket_id == b.id))
    if not others:
        db.add(Garbage(**row))
    db.delete(b)


# ── storing content ──────────────────────────────────────────────────────────

class TooLarge(Exception):
    pass


class _Counted:
    """A body that is counted and hashed while the driver reads it."""

    def __init__(self, body: BinaryIO):
        self._body, self.size, self._md5 = body, 0, hashlib.md5(usedforsecurity=False)

    def read(self, n: int) -> bytes:
        chunk = self._body.read(n)
        self.size += len(chunk)
        if self.size > MAX_OBJECT:
            raise TooLarge
        self._md5.update(chunk)
        return chunk

    @property
    def etag(self) -> str:
        return self._md5.hexdigest()


def reserve(db: Session, b: Bucket) -> Garbage:
    """A backend key for new content, committed: if this process dies during the upload, the sweeper finds what it left."""
    slot = Garbage(bucket_type_id=b.bucket_type_id, backend_bucket=b.backend, backend_key=f"o/{new_id()}", pending=True, not_before=now() + UPLOAD_TIME)
    db.add(slot)
    db.commit()
    return slot


def release(db: Session, slot_id: int) -> None:
    db.rollback()
    slot = db.get(Garbage, slot_id)
    if slot:
        slot.pending, slot.not_before = False, now()
        db.commit()


def claim(db: Session, slot_id: int) -> bool:
    """The content is held from this transaction on; False when the sweeper has taken it for dead."""
    return db.execute(delete(Garbage).where(Garbage.id == slot_id)).rowcount == 1


def store_object(db: Session, b: Bucket, key: str, body: BinaryIO, *, content_type: str, meta_json: str | None, expires_at, only_new: bool) -> ObjectMeta:
    """Upload `body` and make it the content of `key`. Until the last commit the object is what it was."""
    bucket_id, driver = b.id, driver_for(db, b)
    slot = reserve(db, b)
    slot_id, where = slot.id, (slot.backend_bucket, slot.backend_key)
    db.commit()   # no transaction is open while the body comes in
    body = _Counted(body)
    try:
        driver.put_object(*where, body)
    except TooLarge:
        release(db, slot_id)
        raise HTTPException(status_code=413, detail=TOO_LARGE)
    except HTTPException:   # the body itself failed: the client went away
        release(db, slot_id)
        raise
    except Exception as exc:
        release(db, slot_id)
        raise backend_error(f"upload to bucket {bucket_id}", exc)
    try:
        b = lock_bucket(db, bucket_id)
        if not b:
            raise HTTPException(status_code=404, detail="bucket not found")
        old = find_object(db, b, key)
        check_replace(db, b, old, only_new)
        if not claim(db, slot_id):
            raise HTTPException(status_code=409, detail="the upload took too long; try again")
        obj = old or ObjectMeta(bucket_id=b.id, key=key)
        if old:
            _forget(db, b, old)
        obj.backend_key, obj.size, obj.etag = where[1], body.size, body.etag
        obj.content_type, obj.meta_json, obj.expires_at, obj.created_at = content_type, meta_json, expires_at, now()
        db.add(obj)
        b.size_bytes += body.size
        b.object_count += 1
        db.commit()
    except BaseException:
        release(db, slot_id)
        raise
    return obj


def check_replace(db: Session, b: Bucket, old: ObjectMeta | None, only_new: bool) -> None:
    if only_new and live(old):
        raise HTTPException(status_code=412, detail="the object is already there")
    if old and held_by_another(db, b, old):
        raise HTTPException(status_code=409, detail=SHARED_KEY)
