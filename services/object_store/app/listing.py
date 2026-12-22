"""One page of the objects of a bucket, or of their versions."""
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import BigInteger, and_, false, func, literal, or_, select, union_all
from sqlalchemy.orm import Session

from .models import Bucket, ObjectMeta, ObjectVersion, now

BATCH = 1000


def after(prefix: str) -> str | None:
    """The first text in byte order after everything that starts with `prefix`; None when there is no such text."""
    while prefix:
        last = ord(prefix[-1]) + 1
        if last <= 0x10FFFF:
            return prefix[:-1] + chr(0xE000 if last == 0xD800 else last)
        prefix = prefix[:-1]
    return None


def page(db: Session, b: Bucket, prefix: str, delimiter: str, marker: str, limit: int) -> tuple[list[ObjectMeta], list[str], str | None]:
    """(objects, common prefixes, next marker). Both kinds count towards `limit`; the marker is the last entry of the page before."""
    where = [ObjectMeta.bucket_id == b.id, or_(ObjectMeta.expires_at.is_(None), ObjectMeta.expires_at > now())]
    end = after(prefix)
    if end is not None:
        where.append(ObjectMeta.key < end)

    def folder(key: str) -> str | None:
        cut = key.find(delimiter, len(prefix)) if delimiter else -1
        return None if cut < 0 else key[:cut + len(delimiter)]

    start = ObjectMeta.key >= prefix
    if marker and marker >= prefix:
        skip = after(marker) if marker.startswith(prefix) and folder(marker) == marker else None
        start = ObjectMeta.key > marker if skip is None else ObjectMeta.key >= skip
    entries: list[ObjectMeta | str] = []
    while len(entries) <= limit:
        size = min(BATCH, limit + 1 - len(entries)) if not delimiter else BATCH
        rows = db.scalars(select(ObjectMeta).where(*where, start).order_by(ObjectMeta.key).limit(size)).all()
        inside = None
        for row in rows:
            if inside is not None and row.key.startswith(inside):
                continue
            inside = folder(row.key)
            entries.append(inside or row)
            if len(entries) > limit:
                break
        if len(rows) < size:
            break
        # on to the next batch: past the folder this one ended in, or past its last object
        skip = after(inside) if inside is not None else None
        start = ObjectMeta.key >= skip if skip is not None else ObjectMeta.key > rows[-1].key
    more, entries = len(entries) > limit, entries[:limit]
    last = entries[-1] if entries else None
    return ([e for e in entries if not isinstance(e, str)], [e for e in entries if isinstance(e, str)],
            (last if isinstance(last, str) else last.key) if more else None)


class VersionRow(NamedTuple):
    version_id: str
    key: str
    seq: int
    is_marker: bool
    size: int
    content_type: str
    etag: str | None
    meta_json: str | None
    created_at: datetime
    is_latest: bool


CURRENT = 10 ** 17   # the place of the object itself: before all its old versions


def versions(db: Session, b: Bucket, prefix: str, key: str | None, start: tuple[str, int] | None, limit: int) -> tuple[list[VersionRow], bool]:
    """(versions, whether there are more): by key, the newest first, from the one after `start` (key, seq)."""
    def of(model, version_id, seq, is_marker, *order):
        where, end = [model.bucket_id == b.id, model.key >= prefix], after(prefix)
        if end is not None:
            where.append(model.key < end)
        if key is not None:
            where.append(model.key == key)
        if start:
            where.append(or_(model.key > start[0], and_(model.key == start[0], seq < start[1])))
        return (select(version_id.label("version_id"), model.key, seq.label("seq"), is_marker.label("is_marker"), model.size, model.content_type, model.etag,
                       model.meta_json, model.created_at).where(*where).order_by(model.key, *order).limit(limit + 1)).subquery()

    current = of(ObjectMeta, func.coalesce(ObjectMeta.version_id, ObjectMeta.id), literal(CURRENT, BigInteger), false())   # one row per key; PostgreSQL does not order by a constant
    old = of(ObjectVersion, ObjectVersion.version_id, ObjectVersion.seq, ObjectVersion.is_marker, ObjectVersion.seq.desc())
    both = union_all(select(current), select(old)).subquery()
    rows, before = [], start[0] if start else None
    for r in db.execute(select(both).order_by(both.c.key, both.c.seq.desc()).limit(limit + 1)):
        rows.append(VersionRow(*r, is_latest=r.key != before))
        before = r.key
    return rows[:limit], len(rows) > limit
