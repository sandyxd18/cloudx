"""Reading or writing one object with a URL that somebody of the bucket's project has signed. The URL is all it takes: a login that comes
along is not looked at, and every URL that is not good gets the same answer, whether or not there is such a bucket."""
from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

from .. import signing
from ..db import DB
from ..models import Bucket
from .objects import find_live, receive, send

router = APIRouter()

SIGNED = "/signed/{bucket_id}/{key:path}"


def _bucket(db, bucket_id: str, method: str, key: str, expires: str, signature: str) -> Bucket:
    b = db.get(Bucket, bucket_id)
    if not signing.valid(b, method, key, expires, signature):
        raise HTTPException(status_code=403, detail="this URL is not valid, or no longer")
    return b


@router.api_route(SIGNED, methods=["GET", "HEAD"])
def get_signed(bucket_id: str, key: str, request: Request, db: DB, expires: str = "", signature: str = ""):
    b = _bucket(db, bucket_id, "GET", key, expires, signature)
    return send(db, b, find_live(db, b, key), request)


@router.put(SIGNED)
async def put_signed(bucket_id: str, key: str, request: Request, db: DB, expires: str = "", signature: str = ""):
    b = await run_in_threadpool(_bucket, db, bucket_id, "PUT", key, expires, signature)
    if "x-copy-from" in request.headers:
        raise HTTPException(status_code=400, detail="a copy needs a login; send the content")
    return await receive(db, key, request, lambda: b)
