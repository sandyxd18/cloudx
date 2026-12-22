"""Objects that are sent in parts."""
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.concurrency import run_in_threadpool
from shared import policy
from sqlalchemy import func, select

from .. import storage
from ..access import own_bucket
from ..db import DB
from ..models import Bucket, ObjectMeta, Part, Upload
from ..schemas import CompleteIn, UploadIn
from .objects import RequestBody, checked_key, checked_metadata, checked_type, future, object_out, refuse_too_large, utc

router = APIRouter()

Caller = lambda action: Annotated[dict, Depends(policy.require(action))]   # noqa: E731
UPLOAD = "/buckets/{name}/uploads/{upload_id}"


def upload_out(up: Upload, parts: int, size: int) -> dict:
    return {"id": up.id, "bucket_id": up.bucket_id, "key": up.key, "content_type": up.content_type, "metadata": json.loads(up.meta_json or "{}"),
            "expires_at": utc(up.expires_at), "created_at": utc(up.created_at), "part_count": parts, "size": size}


def part_out(p: Part) -> dict:
    return {"number": p.number, "size": p.size, "etag": p.etag, "created_at": utc(p.created_at)}


def _locked(db, name: str, current: dict) -> Bucket:
    b = storage.lock_bucket(db, own_bucket(db, name, current).id)
    if not b:
        raise HTTPException(status_code=404, detail="bucket not found")
    return b


@router.post("/buckets/{name}/uploads", status_code=201)
def start_upload(name: str, payload: UploadIn, current: Caller("object-store:object:put"), db: DB):
    b = own_bucket(db, name, current)
    up = Upload(bucket_id=b.id, key=checked_key(payload.key), content_type=checked_type(payload.content_type), meta_json=checked_metadata(payload.metadata),
                expires_at=future(payload.expires_at) if payload.expires_at else None)
    db.add(up)
    db.commit()
    return upload_out(up, 0, 0)


@router.get("/buckets/{name}/uploads")
def list_uploads(name: str, current: Caller("object-store:object:list"), db: DB, marker: str = "", limit: Annotated[int, Query(ge=1, le=1000)] = 1000):
    b = own_bucket(db, name, current)
    rows = db.execute(select(Upload, func.count(Part.id), func.coalesce(func.sum(Part.size), 0)).outerjoin(Part, Part.version_id == Upload.id)
                      .where(Upload.bucket_id == b.id, Upload.id > marker).group_by(Upload.id).order_by(Upload.id).limit(limit + 1)).all()
    return {"uploads": [upload_out(*r) for r in rows[:limit]], "next_marker": rows[limit - 1][0].id if len(rows) > limit else None}


@router.get(UPLOAD)
def show_upload(name: str, upload_id: str, current: Caller("object-store:object:list"), db: DB):
    up = storage.find_upload(db, own_bucket(db, name, current), upload_id)
    parts = storage.parts_of(db, up.id)
    return {**upload_out(up, len(parts), sum(p.size for p in parts)), "parts": [part_out(p) for p in parts]}


@router.put(UPLOAD + "/parts/{number}")
async def put_part(name: str, upload_id: str, number: Annotated[int, Path(ge=1, le=storage.MAX_PARTS)], request: Request,
                   current: Caller("object-store:object:put"), db: DB):
    """The body is the content of the part; the same number again replaces it."""
    refuse_too_large(request)

    def prepare() -> Bucket:
        b = own_bucket(db, name, current)
        storage.find_upload(db, b, upload_id)
        return b

    b = await run_in_threadpool(prepare)
    return part_out(await run_in_threadpool(storage.store_part, db, b, upload_id, number, RequestBody(request)))


@router.post(UPLOAD + "/complete")
def complete_upload(name: str, upload_id: str, request: Request, current: Caller("object-store:object:put"), db: DB, payload: CompleteIn | None = None):
    """The parts, in the order of their numbers, become the object. Parts that are not named are dropped."""
    b = _locked(db, name, current)
    done = storage.find_version(db, b, upload_id)
    if isinstance(done, ObjectMeta):   # asked again: the answer to the first request was lost
        return object_out(done)
    wanted = None
    if payload and payload.parts is not None:
        wanted = [(p.number, p.etag.strip('"') if p.etag else None) for p in payload.parts]
    obj = storage.complete_upload(db, b, storage.find_upload(db, b, upload_id), wanted, request.headers.get("if-none-match", "").strip() == "*")
    db.commit()
    return object_out(obj)


@router.delete(UPLOAD, status_code=204)
def abort_upload(name: str, upload_id: str, current: Caller("object-store:object:put"), db: DB):
    b = _locked(db, name, current)
    storage.abort_upload(db, b, storage.find_upload(db, b, upload_id))
    db.commit()
