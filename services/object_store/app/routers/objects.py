"""Objects of a bucket. A body is passed on piece by piece in both directions; none is held in memory as a whole."""
import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Annotated
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from shared import policy
from shared.auth_middleware import OptionalAuth
from sqlalchemy.orm import Session
from starlette.requests import ClientDisconnect

from .. import listing, storage
from ..access import own_bucket, readable_bucket
from ..db import DB
from ..models import Bucket, ObjectMeta, now
from ..schemas import ObjectUpdateIn

router = APIRouter()

Caller = lambda action: Annotated[dict, Depends(policy.require(action))]   # noqa: E731
OBJECT = "/buckets/{name}/objects/{key:path}"
META = "x-object-meta-"
NOT_FOUND = "object not found"
# the type is the uploader's choice: a page is shown without scripts and in an origin of its own
AS_DATA = {"Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff"}


# ── what is known of an object ───────────────────────────────────────────────

def _utc(t: datetime | None) -> str | None:
    return t.replace(tzinfo=timezone.utc).isoformat() if t else None


def object_out(o: ObjectMeta) -> dict:
    return {"id": o.id, "bucket_id": o.bucket_id, "key": o.key, "size": o.size, "content_type": o.content_type, "etag": o.etag,
            "metadata": json.loads(o.meta_json or "{}"), "expires_at": _utc(o.expires_at),
            "created_at": o.created_at.isoformat() if o.created_at else None, "last_modified": _utc(o.created_at)}


def _checked_metadata(meta: dict[str, str]) -> str | None:
    if len(meta) > 64:
        raise HTTPException(status_code=400, detail="an object has at most 64 metadata entries")
    for k, v in meta.items():
        if not re.fullmatch(r"[A-Za-z0-9-]{1,128}", k):
            raise HTTPException(status_code=400, detail=f"metadata name {k[:40]!r}: use letters, digits and '-' (at most 128)")
        if not re.fullmatch(r"[\x20-\x7e]{0,256}", v):
            raise HTTPException(status_code=400, detail=f"metadata value of {k!r}: use printable ASCII (at most 256 characters)")
    return json.dumps({k.lower(): v.strip() for k, v in meta.items()}) if meta else None


def _checked_type(value: str) -> str:
    if not re.fullmatch(r"[\x21-\x7e][\x20-\x7e]{0,255}", value):
        raise HTTPException(status_code=400, detail="content type: use printable ASCII (at most 256 characters)")
    return value


def _future(t: datetime) -> datetime:
    t = (t.astimezone(timezone.utc) if t.tzinfo else t).replace(tzinfo=None)
    if t <= now():
        raise HTTPException(status_code=400, detail="the expiry must be in the future")
    return t


def _expiry(request: Request) -> datetime | None:
    """X-Delete-After (seconds from now) or X-Delete-At (seconds since 1970), as in Swift."""
    at, after = request.headers.get("x-delete-at"), request.headers.get("x-delete-after")
    if at is None and after is None:
        return None
    try:
        return _future(now() + timedelta(seconds=int(after)) if after is not None else datetime.fromtimestamp(int(at), timezone.utc))
    except (ValueError, OverflowError, OSError):
        raise HTTPException(status_code=400, detail="X-Delete-After and X-Delete-At take a number of seconds")


# ── listing ──────────────────────────────────────────────────────────────────

@router.get("/buckets/{name}/objects")
def list_objects(name: str, db: DB, current: OptionalAuth = None, prefix: str = "", delimiter: str = "", marker: str = "",
                 limit: Annotated[int, Query(ge=1, le=1000)] = 1000):
    b = readable_bucket(db, name, current, "object-store:object:list")
    objects, prefixes, next_marker = listing.page(db, b, prefix, delimiter, marker, limit)
    return {"objects": [object_out(o) for o in objects], "prefixes": prefixes, "next_marker": next_marker}


# ── reading ──────────────────────────────────────────────────────────────────

def _byte_range(value: str | None, size: int) -> tuple[int, int] | None:
    """The bytes a Range header asks for (both ends included), None for the whole object. 416 for a range outside of it; what is not one
    simple range is ignored, as HTTP allows."""
    m = re.fullmatch(r"bytes=(\d*)-(\d*)", (value or "").strip())
    if not m or m.group(1) == m.group(2) == "":
        return None
    first, last = m.group(1), m.group(2)
    if first == "":
        start, end = max(0, size - int(last)), size - 1
        bad = int(last) == 0 or size == 0
    else:
        start, end = int(first), min(int(last), size - 1) if last else size - 1
        if last and int(last) < start:
            return None
        bad = start >= size
    if bad:
        raise HTTPException(status_code=416, detail="the object has no such bytes", headers={"Content-Range": f"bytes */{size}"})
    return start, end


def _names(value: str | None, etag: str | None) -> bool:
    """Whether an If-Match or If-None-Match header names this etag."""
    if not value:
        return False
    tags = [t.strip().removeprefix("W/").strip('"') for t in value.split(",")]
    return "*" in tags or (etag is not None and etag in tags)


def _found(db: Session, b: Bucket, key: str) -> ObjectMeta:
    obj = storage.find_object(db, b, key)
    if not storage.live(obj):
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    if storage.held_by_another(db, b, obj):
        raise HTTPException(status_code=409, detail=storage.SHARED_KEY)
    return obj


def _open(db: Session, b: Bucket, obj: ObjectMeta, *part):
    try:
        return storage.driver_for(db, b).open_object(b.backend, obj.backend_key or obj.key, *part)
    except FileNotFoundError:
        storage.log.error("the backend has no content for object %s of bucket %s", obj.id, b.id)
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    except Exception as exc:
        raise storage.backend_error(f"read object {obj.id} of bucket {b.id}", exc)


@router.api_route(OBJECT, methods=["GET", "HEAD"])
def get_object(name: str, key: str, request: Request, db: DB, current: OptionalAuth = None):
    b = readable_bucket(db, name, current, "object-store:object:get")
    obj = _found(db, b, key)
    headers = {**AS_DATA, "Accept-Ranges": "bytes", "Cache-Control": "no-cache",
               "Content-Type": obj.content_type,   # not as media_type: that adds a charset to text
               "Last-Modified": format_datetime(obj.created_at.replace(tzinfo=timezone.utc), usegmt=True)}
    if obj.etag:
        headers["ETag"] = f'"{obj.etag}"'
    if obj.expires_at:
        headers["X-Delete-At"] = str(int(obj.expires_at.replace(tzinfo=timezone.utc).timestamp()))
    headers |= {f"X-Object-Meta-{k}": v for k, v in json.loads(obj.meta_json or "{}").items()}

    if request.headers.get("if-match") and not _names(request.headers["if-match"], obj.etag):
        raise HTTPException(status_code=412, detail="the object has another etag")
    if _names(request.headers.get("if-none-match"), obj.etag):
        return Response(status_code=304, headers=headers)

    size, status, part = obj.size, 200, ()
    if request.method == "GET" and (span := _byte_range(request.headers.get("range"), obj.size)):
        headers["Content-Range"] = f"bytes {span[0]}-{span[1]}/{obj.size}"
        size, status, part = span[1] - span[0] + 1, 206, span
    headers["Content-Length"] = str(size)
    if request.method == "HEAD":
        return Response(status_code=200, headers=headers)
    content = _open(db, b, obj, *part)
    db.close()   # a slow reader does not hold a database connection
    return StreamingResponse(content, status_code=status, headers=headers)


# ── writing ──────────────────────────────────────────────────────────────────

class _RequestBody:
    """The body of a request as a file for a worker thread; the event loop fetches the pieces."""

    def __init__(self, request: Request):
        self._pieces, self._loop, self._rest = request.stream(), asyncio.get_running_loop(), b""

    async def _next(self) -> bytes | None:
        return await anext(self._pieces, None)

    def read(self, n: int) -> bytes:
        while not self._rest:
            try:
                piece = asyncio.run_coroutine_threadsafe(self._next(), self._loop).result()
            except ClientDisconnect:
                raise HTTPException(status_code=400, detail="the upload was interrupted")
            if piece is None:
                return b""
            self._rest = piece
        out, self._rest = self._rest[:n], self._rest[n:]
        return out


class _Chunks:
    """An iterator of pieces as a file."""

    def __init__(self, pieces):
        self._pieces, self._rest = pieces, b""

    def read(self, n: int) -> bytes:
        while not self._rest:
            piece = next(self._pieces, None)
            if piece is None:
                return b""
            self._rest = piece
        out, self._rest = self._rest[:n], self._rest[n:]
        return out


def _copy_source(db: Session, value: str, current: dict) -> tuple[Bucket, ObjectMeta]:
    name, _, key = unquote(value).lstrip("/").partition("/")
    if not key:
        raise HTTPException(status_code=400, detail="X-Copy-From is <bucket>/<key>")
    b = readable_bucket(db, name, current, "object-store:object:get")
    return b, _found(db, b, key)


@router.put(OBJECT)
async def put_object(name: str, key: str, request: Request, current: Caller("object-store:object:put"), db: DB):
    """The body is the content (or, from older clients, a form with a `file`); X-Copy-From takes the content of another object."""
    if not 0 < len(key.encode()) <= 1024 or "\0" in key:
        raise HTTPException(status_code=400, detail="a key has 1 to 1024 bytes and no NUL")
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > storage.MAX_OBJECT:
        raise HTTPException(status_code=413, detail=storage.TOO_LARGE)
    only_new = request.headers.get("if-none-match", "").strip() == "*"
    meta = {k[len(META):]: v for k, v in request.headers.items() if k.startswith(META)}
    attrs = {"content_type": request.headers.get("content-type"), "meta_json": _checked_metadata(meta), "expires_at": _expiry(request), "only_new": only_new}

    def prepare() -> Bucket:
        b = own_bucket(db, name, current)
        storage.check_replace(db, b, storage.find_object(db, b, key), only_new)
        return b

    def store(b: Bucket, body) -> dict:
        attrs["content_type"] = _checked_type(attrs["content_type"] or "application/octet-stream")
        return object_out(storage.store_object(db, b, key, body, **attrs))

    def copy(b: Bucket, value: str) -> dict:
        source, obj = _copy_source(db, value, current)
        attrs["content_type"] = attrs["content_type"] or obj.content_type
        attrs["meta_json"] = attrs["meta_json"] or obj.meta_json
        return store(b, _Chunks(_open(db, source, obj)))

    b = await run_in_threadpool(prepare)
    if "x-copy-from" in request.headers:
        return await run_in_threadpool(copy, b, request.headers["x-copy-from"])
    if (attrs["content_type"] or "").startswith("multipart/form-data"):
        async with request.form() as form:
            file = form.get("file")
            if not hasattr(file, "read"):
                raise HTTPException(status_code=422, detail="the form has no file")
            attrs["content_type"] = file.content_type
            return await run_in_threadpool(store, b, file.file)
    return await run_in_threadpool(store, b, _RequestBody(request))


@router.patch(OBJECT)
def update_object(name: str, key: str, payload: ObjectUpdateIn, current: Caller("object-store:object:update"), db: DB):
    b = storage.lock_bucket(db, own_bucket(db, name, current).id)
    if not b:
        raise HTTPException(status_code=404, detail="bucket not found")
    obj = _found(db, b, key)
    if payload.metadata is not None:
        obj.meta_json = _checked_metadata(payload.metadata)
    if payload.content_type is not None:
        obj.content_type = _checked_type(payload.content_type)
    if "expires_at" in payload.model_fields_set:
        obj.expires_at = _future(payload.expires_at) if payload.expires_at else None
    db.commit()
    return object_out(obj)


@router.delete(OBJECT)
def delete_object(name: str, key: str, current: Caller("object-store:object:delete"), db: DB):
    b = storage.lock_bucket(db, own_bucket(db, name, current).id)
    obj = storage.find_object(db, b, key) if b else None
    if obj:
        storage.remove_object(db, b, obj)
        db.commit()
    return {"status": "deleted", "bucket": name, "key": key}
