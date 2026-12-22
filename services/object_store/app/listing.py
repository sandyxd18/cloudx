"""One page of the objects of a bucket."""
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .models import Bucket, ObjectMeta, now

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
