"""The content of objects: where it is in the backend, how it gets there, and how it is let go.

Every new content has a backend key of its own, so replacing an object never touches what a reader is reading. Before it is uploaded a
Garbage row says that nobody holds it yet; the transaction that writes the object row takes that Garbage row away.

A bucket with versioning keeps what is replaced or deleted as ObjectVersion rows. An object sent in parts stays in its parts."""
import functools
import hashlib
import json
import logging
from datetime import timedelta
from typing import BinaryIO, Callable, Iterator

from fastapi import HTTPException
from sqlalchemy import delete, func, insert, literal, select
from sqlalchemy.orm import Session, aliased

from .drivers import ObjectStoreDriver, get_driver
from . import quota
from .models import CONTENT, Bucket, BucketType, Garbage, Grant, ObjectMeta, ObjectVersion, Part, Upload, new_id, now

log = logging.getLogger("object-store-api")

MAX_OBJECT = 5 * 1024 ** 3
UPLOAD_TIME = timedelta(hours=24)     # an upload that takes longer is taken for one that died
GRACE = timedelta(seconds=60)         # for a reader that found the old content just before it was replaced
SHARED_KEY = "another bucket of this name already holds this key (both were made before 1.0.26); use a new bucket"
PART_GRACE = timedelta(hours=1)       # a reader of an object in parts opens the next one only when it gets there
TOO_LARGE = "at most 5 GiB in one request; send a larger object in parts"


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

def _garbage(b: Bucket, key: str, grace: timedelta) -> Garbage:
    return Garbage(bucket_type_id=b.bucket_type_id, backend_bucket=b.backend, backend_key=key, not_before=now() + grace)


def parts_of(db: Session, version: str) -> list[Part]:
    return list(db.scalars(select(Part).where(Part.version_id == version).order_by(Part.number)))


def _drop_parts(db: Session, b: Bucket, parts: list[Part], grace: timedelta) -> None:
    for p in parts:
        db.add(_garbage(b, p.backend_key, grace))
        db.delete(p)
    db.flush()   # the place of a part may be taken again in this transaction


def _discard(db: Session, b: Bucket, row: ObjectMeta | ObjectVersion) -> None:
    """Nobody holds the content of `row` any more (the row is changed or deleted by the caller)."""
    if row.part_count:
        _drop_parts(db, b, parts_of(db, row.version), PART_GRACE)
    elif isinstance(row, ObjectVersion):
        if not row.is_marker:
            db.add(_garbage(b, row.backend_key or row.key, GRACE))
    elif not held_by_another(db, b, row):
        db.add(_garbage(b, row.backend_key or row.key, GRACE))


def _kept(b: Bucket, obj: ObjectMeta) -> bool:
    """Whether the content of `obj` stays as an old version when it is replaced or deleted."""
    return b.versioning == "enabled" or (b.versioning == "suspended" and obj.versioned)


def _retire(db: Session, b: Bucket, obj: ObjectMeta) -> None:
    """The content of `obj` is no longer the object's: it becomes an old version, or garbage."""
    b.size_bytes = max(0, b.size_bytes - obj.size)
    b.object_count = max(0, b.object_count - 1)
    if _kept(b, obj):
        db.add(ObjectVersion(version_id=obj.version, bucket_id=b.id, key=obj.key, retired_at=now(), **{c: getattr(obj, c) for c in CONTENT}))
        b.other_bytes += obj.size
        db.flush()
    else:
        _discard(db, b, obj)


def lock_bucket(db: Session, bucket_id: str) -> Bucket | None:
    """The bucket with its row locked: its counters and the rows of its objects change one request at a time."""
    return db.execute(select(Bucket).where(Bucket.id == bucket_id).with_for_update().execution_options(populate_existing=True)).scalar_one_or_none()


def locked(db: Session, b: Bucket) -> Bucket:
    if not (b := lock_bucket(db, b.id)):
        raise HTTPException(status_code=404, detail="bucket not found")
    return b


def find_object(db: Session, b: Bucket, key: str) -> ObjectMeta | None:
    """The object, also one that has expired and is not removed yet."""
    return db.execute(select(ObjectMeta).where(ObjectMeta.bucket_id == b.id, ObjectMeta.key == key)
                      .execution_options(populate_existing=True)).scalar_one_or_none()


def live(obj: ObjectMeta | None) -> bool:
    return obj is not None and (obj.expires_at is None or obj.expires_at > now())


def _newest(db: Session, b: Bucket, key: str) -> ObjectVersion | None:
    return db.scalars(select(ObjectVersion).where(ObjectVersion.bucket_id == b.id, ObjectVersion.key == key).order_by(ObjectVersion.seq.desc()).limit(1)).first()


def remove_object(db: Session, b: Bucket, obj: ObjectMeta) -> str | None:
    """Delete the object as everybody sees it. When old versions of it stay, a marker says so; its version id."""
    _retire(db, b, obj)
    db.delete(obj)
    db.flush()
    if not _newest(db, b, obj.key):
        return None
    marker = ObjectVersion(version_id=new_id(), bucket_id=b.id, key=obj.key, is_marker=True)
    db.add(marker)
    db.flush()
    return marker.version_id


def find_version(db: Session, b: Bucket, version_id: str, key: str | None = None) -> ObjectMeta | ObjectVersion | None:
    """The object or old version with that version id, of `key` when it is given."""
    for model, ids in ((ObjectVersion, [ObjectVersion.version_id == version_id]),
                       (ObjectMeta, [ObjectMeta.version_id == version_id]),
                       (ObjectMeta, [ObjectMeta.id == version_id, ObjectMeta.version_id.is_(None)])):
        where = [model.bucket_id == b.id, *ids] + ([model.key == key] if key is not None else [])
        if row := db.scalars(select(model).where(*where).execution_options(populate_existing=True)).first():
            return row
    return None


def remove_version(db: Session, b: Bucket, row: ObjectMeta | ObjectVersion, restore: bool = True) -> None:
    """Delete one version for good. When it was what everybody saw, or the marker on top, the version before it is seen again, but for
    `restore=False`."""
    key = row.key
    if isinstance(row, ObjectMeta):
        b.size_bytes = max(0, b.size_bytes - row.size)
        b.object_count = max(0, b.object_count - 1)
    else:
        b.other_bytes = max(0, b.other_bytes - row.size)
    _discard(db, b, row)
    db.delete(row)
    db.flush()
    if find_object(db, b, key):
        return
    newest = _newest(db, b, key)
    if newest and not newest.is_marker:
        if restore:
            restore_version(db, b, newest)
    elif newest and not db.scalar(select(ObjectVersion.seq).where(ObjectVersion.bucket_id == b.id, ObjectVersion.key == key,
                                                                 ObjectVersion.is_marker.is_(False)).limit(1)):
        db.execute(delete(ObjectVersion).where(ObjectVersion.bucket_id == b.id, ObjectVersion.key == key))   # markers that hide nothing


def restore_version(db: Session, b: Bucket, version: ObjectVersion) -> ObjectMeta:
    """The old version becomes the object; what was the object becomes an old version. No content is copied."""
    content = {c: getattr(version, c) for c in CONTENT} | {"created_at": now()}
    version_id, key = version.version_id, version.key
    b.other_bytes = max(0, b.other_bytes - version.size)
    db.delete(version)
    db.flush()
    return _set_object(db, b, key, version_id=version_id, versioned=True, expires_at=None, **content)


def remove_bucket(db: Session, b: Bucket) -> None:
    """The bucket's rows go now; its content and the backend bucket become garbage."""
    others = sharing(db, b)
    held = select(func.coalesce(ObjectMeta.backend_key, ObjectMeta.key)).where(ObjectMeta.bucket_id == b.id, ObjectMeta.part_count == 0)
    if others:
        twin = aliased(ObjectMeta)
        held = held.where(ObjectMeta.backend_key.is_not(None) | ~select(twin.id).where(
            twin.bucket_id.in_(others), twin.key == ObjectMeta.key, twin.backend_key.is_(None)).exists())
    old = select(func.coalesce(ObjectVersion.backend_key, ObjectVersion.key)).where(
        ObjectVersion.bucket_id == b.id, ObjectVersion.part_count == 0, ObjectVersion.is_marker.is_(False))
    row = {"bucket_type_id": b.bucket_type_id, "backend_bucket": b.backend, "pending": False, "not_before": now() + GRACE, "attempts": 0}
    for keys in (held, old, select(Part.backend_key).where(Part.bucket_id == b.id)):
        keys = keys.add_columns(*(literal(v, Garbage.__table__.c[k].type) for k, v in row.items()))
        db.execute(insert(Garbage).from_select(["backend_key", *row], keys))
    for model in (ObjectMeta, ObjectVersion, Part, Upload, Grant):
        db.execute(delete(model).where(model.bucket_id == b.id))
    if not others:
        db.add(Garbage(**row))
    db.delete(b)


def in_use(db: Session, b: Bucket) -> bool:
    return any(db.scalar(select(model.bucket_id).where(model.bucket_id == b.id).limit(1)) for model in (ObjectMeta, ObjectVersion, Upload))


# ── reading content ──────────────────────────────────────────────────────────

def open_content(db: Session, b: Bucket, row: ObjectMeta | ObjectVersion, start: int | None = None, end: int | None = None) -> Iterator[bytes]:
    """The content of an object or old version, or its bytes `start` to `end` (both included). FileNotFoundError at once when the backend
    does not have the beginning. The database is not used once this has returned."""
    driver, where = driver_for(db, b), b.backend
    if not row.part_count:
        return driver.open_object(where, row.backend_key or row.key, *(() if start is None else (start, end)))
    first, last = start or 0, row.size - 1 if end is None else end
    pieces, at = [], 0
    for p in parts_of(db, row.version):
        if p.size and at <= last and at + p.size > first:
            whole = first <= at and at + p.size - 1 <= last
            pieces.append((p.backend_key, () if whole else (max(0, first - at), min(p.size, last - at + 1) - 1)))
        at += p.size
    if at != row.size:
        raise FileNotFoundError(f"parts of {row.version}")
    if not pieces:
        return iter(())
    opened = driver.open_object(where, pieces[0][0], *pieces[0][1])

    def read():
        yield from opened
        for key, span in pieces[1:]:
            yield from driver.open_object(where, key, *span)
    return read()


# ── storing content ──────────────────────────────────────────────────────────

class _Counted:
    """A body that is counted and hashed while the driver reads it; 413 as soon as it is longer than `most`."""

    def __init__(self, body: BinaryIO, most: int, why: str):
        self._body, self._most, self._why = body, most, why
        self.size, self._md5 = 0, hashlib.md5(usedforsecurity=False)

    def read(self, n: int) -> bytes:
        chunk = self._body.read(n)
        self.size += len(chunk)
        if self.size > self._most:
            raise HTTPException(status_code=413, detail=self._why)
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


def _upload(db: Session, b: Bucket, body: BinaryIO, freed: int, record: Callable[[Bucket, str, _Counted], object]):
    """Put `body` into the backend, then call `record(bucket, backend key, body)` with the bucket locked; it writes the rows that hold the
    content, and all is committed together. Whatever fails, nobody holds the content and the sweeper removes it. `freed` is the size of
    what the new content replaces; a body that says how long it is (`declared`) and does not fit is refused before it is read."""
    bucket_id, driver, limits = b.id, driver_for(db, b), quota.limits_of(b.project_id)
    most, why = min((MAX_OBJECT, TOO_LARGE), quota.room(db, b, limits, freed) or (MAX_OBJECT, TOO_LARGE))
    if (getattr(body, "declared", None) or 0) > most:
        raise HTTPException(status_code=413, detail=why)
    slot = reserve(db, b)
    slot_id, where = slot.id, (slot.backend_bucket, slot.backend_key)
    db.commit()   # no transaction is open while the body comes in
    body = _Counted(body, most, why)
    try:
        driver.put_object(*where, body)
    except HTTPException:   # the body itself: too long, or the client went away
        release(db, slot_id)
        raise
    except Exception as exc:
        release(db, slot_id)
        raise backend_error(f"upload to bucket {bucket_id}", exc)
    try:
        b = lock_bucket(db, bucket_id)
        if not b:
            raise HTTPException(status_code=404, detail="bucket not found")
        before = quota.counters(b)
        result = record(b, where[1], body)
        quota.check_growth(db, b, limits, before)
        if not claim(db, slot_id):
            raise HTTPException(status_code=409, detail="the upload took too long; try again")
        db.commit()
    except BaseException:
        release(db, slot_id)
        raise
    return result


def _set_object(db: Session, b: Bucket, key: str, *, version_id: str, **fields) -> ObjectMeta:
    """Make this content the object `key`, in place of what is there."""
    obj = find_object(db, b, key)
    if obj:
        _retire(db, b, obj)
    else:
        obj = ObjectMeta(bucket_id=b.id, key=key)
        db.add(obj)
    obj.version_id = version_id
    for name, value in {"part_count": 0, "versioned": b.versioning == "enabled", "created_at": now(), **fields}.items():
        setattr(obj, name, value)
    b.size_bytes += obj.size
    b.object_count += 1
    db.flush()
    return obj


def store_object(db: Session, b: Bucket, key: str, body: BinaryIO, *, content_type: str, meta_json: str | None, expires_at, only_new: bool) -> ObjectMeta:
    """Upload `body` and make it the content of `key`. Until the last commit the object is what it was."""
    def record(b: Bucket, backend_key: str, body: _Counted) -> ObjectMeta:
        check_replace(db, b, find_object(db, b, key), only_new)
        return _set_object(db, b, key, version_id=new_id(), backend_key=backend_key, size=body.size, etag=body.etag,
                           content_type=content_type, meta_json=meta_json, expires_at=expires_at)
    old = find_object(db, b, key)
    if not old and b.max_objects is not None and b.object_count >= b.max_objects:   # `record` would find out, after the upload
        raise HTTPException(status_code=413, detail=quota.too_many(b))
    return _upload(db, b, body, old.size if old and not _kept(b, old) else 0, record)


def check_replace(db: Session, b: Bucket, old: ObjectMeta | None, only_new: bool) -> None:
    if only_new and live(old):
        raise HTTPException(status_code=412, detail="the object is already there")
    if old and held_by_another(db, b, old):
        raise HTTPException(status_code=409, detail=SHARED_KEY)


# ── objects in parts ─────────────────────────────────────────────────────────

MAX_PARTS = 1000


def find_upload(db: Session, b: Bucket, upload_id: str) -> Upload:
    up = db.scalars(select(Upload).where(Upload.id == upload_id, Upload.bucket_id == b.id).execution_options(populate_existing=True)).first()
    if not up:
        raise HTTPException(status_code=404, detail="upload not found")
    return up


def store_part(db: Session, b: Bucket, upload_id: str, number: int, body: BinaryIO) -> Part:
    same = select(Part).where(Part.version_id == upload_id, Part.number == number)

    def record(b: Bucket, backend_key: str, body: _Counted) -> Part:
        find_upload(db, b, upload_id)
        old = list(db.scalars(same))
        _drop_parts(db, b, old, GRACE)
        part = Part(bucket_id=b.id, version_id=upload_id, number=number, backend_key=backend_key, size=body.size, etag=body.etag)
        db.add(part)
        b.other_bytes += body.size - sum(p.size for p in old)
        return part
    return _upload(db, b, body, sum(p.size for p in db.scalars(same)), record)


def complete_upload(db: Session, b: Bucket, up: Upload, wanted: list[tuple[int, str | None]] | None, only_new: bool) -> ObjectMeta:
    """The parts, or those of `wanted` (number, etag), become the object. As in S3 its etag is the MD5 of the MD5s of the parts, and their
    number. The bucket is locked."""
    before = b.object_count
    parts = parts_of(db, up.id)
    b.other_bytes = max(0, b.other_bytes - sum(p.size for p in parts))
    if wanted is not None:
        have, asked = {p.number: p for p in parts}, dict(wanted)
        if len(asked) != len(wanted):
            raise HTTPException(status_code=400, detail="a part is named twice")
        for number, etag in wanted:
            if number not in have or etag not in (None, have[number].etag):
                raise HTTPException(status_code=400, detail=f"part {number} was not uploaded, or has another etag")
        _drop_parts(db, b, [p for p in parts if p.number not in asked], timedelta(0))
        parts = [p for p in parts if p.number in asked]
    if not parts:
        raise HTTPException(status_code=400, detail="the upload has no parts")
    check_replace(db, b, find_object(db, b, up.key), only_new)
    etag = hashlib.md5(b"".join(bytes.fromhex(p.etag) for p in parts), usedforsecurity=False).hexdigest()
    obj = _set_object(db, b, up.key, version_id=up.id, backend_key=f"parts/{up.id}", part_count=len(parts), size=sum(p.size for p in parts),
                      etag=f"{etag}-{len(parts)}", content_type=up.content_type, meta_json=up.meta_json, expires_at=up.expires_at)
    quota.check_count(b, before)   # the bytes of the parts are counted already
    db.delete(up)
    return obj


def abort_upload(db: Session, b: Bucket, up: Upload) -> None:
    parts = parts_of(db, up.id)
    b.other_bytes = max(0, b.other_bytes - sum(p.size for p in parts))
    _drop_parts(db, b, parts, timedelta(0))
    db.delete(up)
