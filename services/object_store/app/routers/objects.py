"""Objects of a bucket. A body is passed on piece by piece in both directions; none is held in memory as a whole."""
import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Annotated, Callable
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from shared import policy
from shared.auth_middleware import OptionalAuth
from sqlalchemy.orm import Session
from starlette.requests import ClientDisconnect

from .. import listing, storage
from ..access import own_bucket, readable_bucket, writable_bucket
from ..db import DB
from ..models import Bucket, ObjectMeta, ObjectVersion, now
from ..schemas import ObjectUpdateIn

router = APIRouter()

Caller = lambda action: Annotated[dict, Depends(policy.require(action))]   # noqa: E731
OBJECT = "/buckets/{name}/objects/{key:path}"
META = "x-object-meta-"
NOT_FOUND = "object not found"
# the type is the uploader's choice: a page is shown without scripts and in an origin of its own
AS_DATA = {"Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff"}


# ── what is known of an object ───────────────────────────────────────────────

def utc(t: datetime | None) -> str | None:
    return t.replace(tzinfo=timezone.utc).isoformat() if t else None


def object_out(o: ObjectMeta) -> dict:
    return {"id": o.id, "bucket_id": o.bucket_id, "key": o.key, "version_id": o.version, "size": o.size, "content_type": o.content_type, "etag": o.etag,
            "metadata": json.loads(o.meta_json or "{}"), "expires_at": utc(o.expires_at),
            "created_at": o.created_at.isoformat() if o.created_at else None, "last_modified": utc(o.created_at)}


def checked_metadata(meta: dict[str, str]) -> str | None:
    if len(meta) > 64:
        raise HTTPException(status_code=400, detail="an object has at most 64 metadata entries")
    for k, v in meta.items():
        if not re.fullmatch(r"[A-Za-z0-9-]{1,128}", k):
            raise HTTPException(status_code=400, detail=f"metadata name {k[:40]!r}: use letters, digits and '-' (at most 128)")
        if not re.fullmatch(r"[\x20-\x7e]{0,256}", v):
            raise HTTPException(status_code=400, detail=f"metadata value of {k!r}: use printable ASCII (at most 256 characters)")
    return json.dumps({k.lower(): v.strip() for k, v in meta.items()}) if meta else None


def checked_type(value: str) -> str:
    if not re.fullmatch(r"[\x21-\x7e][\x20-\x7e]{0,255}", value):
        raise HTTPException(status_code=400, detail="content type: use printable ASCII (at most 256 characters)")
    return value


def future(t: datetime) -> datetime:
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
        return future(now() + timedelta(seconds=int(after)) if after is not None else datetime.fromtimestamp(int(at), timezone.utc))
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


def find_live(db: Session, b: Bucket, key: str) -> ObjectMeta:
    obj = storage.find_object(db, b, key)
    if not storage.live(obj):
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    if storage.held_by_another(db, b, obj):
        raise HTTPException(status_code=409, detail=storage.SHARED_KEY)
    return obj


def _found_version(db: Session, name: str, key: str, version_id: str, current: dict | None) -> tuple[Bucket, ObjectMeta | ObjectVersion]:
    """An old version is for the project of the bucket only, also when the bucket is public: what was deleted must not stay readable."""
    if not current:
        raise HTTPException(status_code=401, detail="authentication required: old versions are not public")
    b = own_bucket(db, name, current)
    for action in ("object-store:object:get", "object-store:version:get"):
        policy.check(action, current)
    row = storage.find_version(db, b, version_id, key)
    if not row or getattr(row, "is_marker", False):
        raise HTTPException(status_code=404, detail="version not found" if not row else "this version says that the object was deleted")
    return b, row


def _open(db: Session, b: Bucket, obj: ObjectMeta | ObjectVersion, *part):
    try:
        return storage.open_content(db, b, obj, *part)
    except FileNotFoundError:
        storage.log.error("the backend has no content for object %s of bucket %s", obj.id, b.id)
        raise HTTPException(status_code=404, detail=NOT_FOUND)
    except Exception as exc:
        raise storage.backend_error(f"read object {obj.id} of bucket {b.id}", exc)


@router.api_route(OBJECT, methods=["GET", "HEAD"])
def get_object(name: str, key: str, request: Request, db: DB, current: OptionalAuth = None, version_id: str | None = None):
    if version_id:
        b, obj = _found_version(db, name, key, version_id, current)
    else:
        b = readable_bucket(db, name, current, "object-store:object:get")
        obj = find_live(db, b, key)
    return send(db, b, obj, request)


def send(db: Session, b: Bucket, obj: ObjectMeta | ObjectVersion, request: Request) -> Response:
    """The answer to a GET or HEAD of this content."""
    expires_at = getattr(obj, "expires_at", None)   # an old version has none
    headers = {**AS_DATA, "Accept-Ranges": "bytes", "Cache-Control": "no-cache",
               "Content-Type": obj.content_type,   # not as media_type: that adds a charset to text
               "Last-Modified": format_datetime(obj.created_at.replace(tzinfo=timezone.utc), usegmt=True), "X-Object-Version-Id": obj.version}
    if obj.etag:
        headers["ETag"] = f'"{obj.etag}"'
    if expires_at:
        headers["X-Delete-At"] = str(int(expires_at.replace(tzinfo=timezone.utc).timestamp()))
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

class RequestBody:
    """The body of a request as a file for a worker thread; the event loop fetches the pieces."""

    def __init__(self, request: Request):
        self._pieces, self._loop, self._rest = request.stream(), asyncio.get_running_loop(), b""
        length = request.headers.get("content-length", "")
        self.declared = int(length) if length.isdigit() else None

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

    def __init__(self, pieces, size: int):
        self._pieces, self._rest, self.declared = pieces, b"", size

    def read(self, n: int) -> bytes:
        while not self._rest:
            piece = next(self._pieces, None)
            if piece is None:
                return b""
            self._rest = piece
        out, self._rest = self._rest[:n], self._rest[n:]
        return out


def _copy_source(db: Session, value: str, current: dict) -> tuple[Bucket, ObjectMeta | ObjectVersion]:
    path, _, query = value.partition("?")   # a "?" of the key itself is quoted
    name, _, key = unquote(path).lstrip("/").partition("/")
    if not key:
        raise HTTPException(status_code=400, detail="X-Copy-From is <bucket>/<key>, URL-quoted, and may end in ?version_id=<id>")
    if query:
        if not query.startswith("version_id="):
            raise HTTPException(status_code=400, detail="X-Copy-From: only version_id may follow the '?'")
        b, obj = _found_version(db, name, key, unquote(query.removeprefix("version_id=")), current)
    else:
        b = readable_bucket(db, name, current, "object-store:object:get")
        obj = find_live(db, b, key)
    if obj.size > storage.MAX_OBJECT:
        raise HTTPException(status_code=413, detail="only an object of at most 5 GiB can be copied")
    return b, obj


def checked_key(key: str) -> str:
    if not 0 < len(key.encode()) <= 1024 or "\0" in key:
        raise HTTPException(status_code=400, detail="a key has 1 to 1024 bytes and no NUL")
    return key


def refuse_too_large(request: Request) -> None:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > storage.MAX_OBJECT:
        raise HTTPException(status_code=413, detail=storage.TOO_LARGE)


@router.put(OBJECT)
async def put_object(name: str, key: str, request: Request, current: Caller("object-store:object:put"), db: DB):
    """The body is the content (or, from older clients, a form with a `file`); X-Copy-From takes the content of another object."""
    return await receive(db, key, request, lambda: writable_bucket(db, name, current), current)


async def receive(db: Session, key: str, request: Request, find_bucket: Callable[[], Bucket], current: dict | None = None) -> dict:
    """Make what the request brings the content of `key`."""
    checked_key(key)
    refuse_too_large(request)
    only_new = request.headers.get("if-none-match", "").strip() == "*"
    meta = {k[len(META):]: v for k, v in request.headers.items() if k.startswith(META)}
    attrs = {"content_type": request.headers.get("content-type"), "meta_json": checked_metadata(meta), "expires_at": _expiry(request), "only_new": only_new}

    def prepare() -> Bucket:
        b = find_bucket()
        storage.check_replace(db, b, storage.find_object(db, b, key), only_new)
        return b

    def store(b: Bucket, body) -> dict:
        attrs["content_type"] = checked_type(attrs["content_type"] or "application/octet-stream")
        return object_out(storage.store_object(db, b, key, body, **attrs))

    def copy(b: Bucket, value: str) -> dict:
        source, obj = _copy_source(db, value, current)
        attrs["content_type"] = attrs["content_type"] or obj.content_type
        attrs["meta_json"] = attrs["meta_json"] or obj.meta_json
        return store(b, _Chunks(_open(db, source, obj), obj.size))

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
    return await run_in_threadpool(store, b, RequestBody(request))


@router.patch(OBJECT)
def update_object(name: str, key: str, payload: ObjectUpdateIn, current: Caller("object-store:object:update"), db: DB):
    b = storage.locked(db, writable_bucket(db, name, current))
    obj = find_live(db, b, key)
    if payload.metadata is not None:
        obj.meta_json = checked_metadata(payload.metadata)
    if payload.content_type is not None:
        obj.content_type = checked_type(payload.content_type)
    if "expires_at" in payload.model_fields_set:
        obj.expires_at = future(payload.expires_at) if payload.expires_at else None
    db.commit()
    return object_out(obj)


@router.delete(OBJECT)
def delete_object(name: str, key: str, current: Caller("object-store:object:delete"), db: DB, version_id: str | None = None):
    """Without a version the object, which a bucket with versioning keeps as an old version; with one that version, for good."""
    if version_id:
        policy.check("object-store:version:delete", current)
    b, marker = storage.locked(db, (own_bucket if version_id else writable_bucket)(db, name, current)), None
    if version_id:
        row = storage.find_version(db, b, version_id, key)
        if not row:
            raise HTTPException(status_code=404, detail="version not found")
        storage.remove_version(db, b, row)
    elif (obj := storage.find_object(db, b, key)):
        marker = storage.remove_object(db, b, obj)
    db.commit()
    return {"status": "deleted", "bucket": name, "key": key, "version_id": version_id, "delete_marker": marker}
