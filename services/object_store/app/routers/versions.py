"""Old versions of the objects of a bucket that keeps them."""
import json
import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from shared import policy

from .. import listing, quota, storage
from ..access import own_bucket
from ..db import DB
from ..models import ObjectVersion
from .objects import object_out, utc

router = APIRouter()

Caller = lambda action: Annotated[dict, Depends(policy.require(action))]   # noqa: E731


def version_out(v: listing.VersionRow) -> dict:
    return {"version_id": v.version_id, "key": v.key, "is_latest": v.is_latest, "is_delete_marker": v.is_marker, "size": v.size,
            "content_type": None if v.is_marker else v.content_type, "etag": v.etag, "metadata": json.loads(v.meta_json or "{}"),
            "last_modified": utc(v.created_at)}


@router.get("/buckets/{name}/versions")
def list_versions(name: str, current: Caller("object-store:version:list"), db: DB, prefix: str = "", key: str | None = None,
                  marker: str | None = None, limit: Annotated[int, Query(ge=1, le=1000)] = 1000):
    """The objects and their old versions, by key and the newest first."""
    b = own_bucket(db, name, current)
    start = None
    if marker is not None:
        if not (m := re.fullmatch(r"(\d{1,18}):(.*)", marker, re.DOTALL)):
            raise HTTPException(status_code=400, detail="marker: use the next_marker of the page before")
        start = (m.group(2), int(m.group(1)))
    rows, more = listing.versions(db, b, prefix, key, start, limit)
    return {"versions": [version_out(v) for v in rows], "next_marker": f"{rows[-1].seq}:{rows[-1].key}" if more else None}


@router.post("/buckets/{name}/versions/{version_id}/restore")
def restore_version(name: str, version_id: str, current: Caller("object-store:version:restore"), db: DB):
    """Make an old version the object again; what is the object now becomes an old version."""
    b = storage.locked(db, own_bucket(db, name, current))
    row = storage.find_version(db, b, version_id)
    if not row:
        raise HTTPException(status_code=404, detail="version not found")
    if isinstance(row, ObjectVersion):
        if row.is_marker:
            raise HTTPException(status_code=400, detail="this version says that the object was deleted; delete it to have the version before it back")
        before = b.object_count
        row = storage.restore_version(db, b, row)
        quota.check_count(b, before)
        db.commit()
    return object_out(row)
