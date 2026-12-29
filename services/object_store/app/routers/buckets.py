"""Buckets of a project."""
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException
from shared import catalog, dns_names, domain_scope, policy
from shared.auth_middleware import InternalAuth
from sqlalchemy import delete, func, select

from .. import quota, signing
from ..access import buckets_of, find_bucket, own_bucket, own_project, shared_buckets
from ..db import DB
from ..models import Bucket, BucketType, Garbage, Grant, new_id, now
from ..schemas import AclIn, BucketIn, BucketUpdateIn, Grantees, KeysIn, LifecycleIn, SignIn, SignManyIn
from ..storage import backend_error, claim, driver_of, find_object, in_use, locked, release, remove_bucket, remove_object, sharing
from .bucket_types import find_type
from .objects import checked_key

router = APIRouter()
log = logging.getLogger("object-store-api")

Caller = lambda action: Annotated[dict, Depends(policy.require(action))]   # noqa: E731


def public_base() -> str | None:
    """The address of this API for everybody: through the dashboard when GATEWAY_BASE_URL names it, else that of the catalog."""
    gateway = os.getenv("GATEWAY_BASE_URL", "").strip().rstrip("/")
    if gateway:
        return f"{gateway}/api/object-store"
    try:
        return catalog.url("object-store", "public").rstrip("/")
    except catalog.CatalogError as exc:
        log.warning("no public address: %s", exc)
        return None


def endpoint_url(name: str) -> str | None:
    """Where the bucket's objects are for a reader: at the dashboard when GATEWAY_BASE_URL names it, else at the public address of this API."""
    gateway = os.getenv("GATEWAY_BASE_URL", "").strip().rstrip("/")
    if gateway:
        return f"{gateway}/storage/{name}/"
    base = public_base()
    return base and f"{base}/buckets/{name}/objects/"


def bucket_out(b: Bucket, bt: BucketType | None = None) -> dict:
    out = {
        "id": b.id, "name": b.name, "project_id": b.project_id, "bucket_type_id": b.bucket_type_id, "visibility": b.visibility,
        "endpoint_url": endpoint_url(b.name), "status": b.status, "size_bytes": b.size_bytes, "object_count": b.object_count,
        "other_bytes": b.other_bytes, "versioning": b.versioning, "max_bytes": b.max_bytes, "max_objects": b.max_objects,
        "created_at": b.created_at.isoformat() if b.created_at else None,
    }
    if bt:
        out["bucket_type"] = {"id": bt.id, "name": bt.name, "driver": bt.driver}
    return out


def _shared_out(b: Bucket, access: list[str]) -> dict:
    """What those see of a bucket who only share it."""
    return {"id": b.id, "name": b.name, "project_id": b.project_id, "endpoint_url": endpoint_url(b.id), "access": access}


def _locked(db, name: str, current: dict) -> Bucket:
    return locked(db, own_bucket(db, name, current))


@router.post("/buckets", status_code=201)
def create_bucket(payload: BucketIn, current: Caller("object-store:bucket:create"), db: DB):
    project_id = own_project(current)
    if not project_id:   # before the backend bucket is made (domain_scope would only stop the row)
        raise HTTPException(status_code=400, detail=domain_scope.CREATE_REFUSED)
    if payload.bucket_type_id:
        bt = find_type(db, payload.bucket_type_id)
    else:
        bt = db.scalars(select(BucketType).order_by(BucketType.is_default.desc(), BucketType.created_at).limit(1)).first()
    if not bt:
        raise HTTPException(status_code=404, detail="no bucket type available")
    if db.query(Bucket).filter_by(name=payload.name, project_id=project_id).first():
        raise HTTPException(status_code=409, detail="bucket name already exists in this project")
    limits = quota.limits_of(project_id)
    quota.check_buckets(db, project_id, limits)

    # the backend bucket is named after the id: the name is only unique in its project
    bucket_id = new_id()
    slot = Garbage(bucket_type_id=bt.id, backend_bucket=f"cx-{bucket_id}", backend_key=None, pending=True, not_before=now() + timedelta(hours=1))
    db.add(slot)
    db.commit()
    slot_id = slot.id
    try:
        driver_of(bt).create_bucket(f"cx-{bucket_id}")
    except Exception as exc:
        release(db, slot_id)
        raise backend_error(f"create bucket {bucket_id}", exc)
    try:
        quota.check_buckets(db, project_id, limits)   # again: others may have been made meanwhile
    except HTTPException:
        release(db, slot_id)
        raise
    claim(db, slot_id)
    b = Bucket(id=bucket_id, name=payload.name, backend_name=f"cx-{bucket_id}", project_id=project_id, bucket_type_id=bt.id, visibility=payload.visibility)
    db.add(b)
    db.commit()
    dns_names.register(f"bucket:{b.id}", project_id, dns_names.bucket_fqdn(b.name, project_id, dns_names.base()), "A", [dns_names.bucket_address()])
    return bucket_out(b, bt)


@router.get("/buckets")
def list_buckets(current: Caller("object-store:bucket:list"), db: DB, shared: bool = False):
    """The buckets of the project; with `shared` those of others that are shared with the caller."""
    if shared:
        return {"buckets": [_shared_out(*row) for row in shared_buckets(db, current)]}
    return {"buckets": [bucket_out(b) for b in buckets_of(db, current)]}


@router.get("/internal/buckets", dependencies=[InternalAuth])
def internal_buckets(db: DB):
    """Every bucket with the bytes that count for its quota, for billing."""
    return {"items": [{"id": b.id, "name": b.name, "project_id": b.project_id, "bytes": b.size_bytes + b.other_bytes, "status": b.status,
                       "created_at": b.created_at} for b in db.scalars(select(Bucket))]}


@router.get("/usage")
def show_usage(current: Caller("object-store:bucket:list"), db: DB):
    """What the project uses and may use; a limit of null is none (or auth-api did not answer)."""
    project_id = own_project(current)
    if not project_id:
        raise HTTPException(status_code=400, detail="usage is that of a project; use a project-scoped token")
    limits = quota.limits_of(project_id)
    buckets, objects = db.execute(select(func.count(), func.coalesce(func.sum(Bucket.object_count), 0)).where(Bucket.project_id == project_id)).one()
    gb = limits.get("max_object_gb")
    return {"project_id": project_id, "buckets": buckets, "max_buckets": limits.get("max_buckets"), "objects": int(objects),
            "bytes": quota.used_bytes(db, [project_id]), "max_bytes": None if gb is None else gb * quota.GIB}


@router.get("/buckets/{name}")
def show_bucket(name: str, current: Caller("object-store:bucket:show"), db: DB):
    b = find_bucket(db, name, current)
    if not b and (shared := shared_buckets(db, current, name)):
        return _shared_out(*shared[0])
    b = b or own_bucket(db, name, current)   # 404
    return bucket_out(b, db.get(BucketType, b.bucket_type_id))


@router.patch("/buckets/{name}")
def update_bucket(name: str, payload: BucketUpdateIn, current: Caller("object-store:bucket:update"), db: DB):
    b = _locked(db, name, current)
    if payload.versioning == "enabled" and sharing(db, b):
        raise HTTPException(status_code=409, detail="this bucket was made before 1.0.26 and shares its storage with another one; use a new bucket for versioning")
    if payload.versioning and not (payload.versioning == "suspended" and b.versioning == "off"):
        b.versioning = payload.versioning
    if payload.visibility:
        b.visibility = payload.visibility
    for limit in payload.model_fields_set & {"max_bytes", "max_objects"}:
        setattr(b, limit, getattr(payload, limit))
    db.commit()
    return bucket_out(b, db.get(BucketType, b.bucket_type_id))


@router.get("/buckets/{name}/acl")
def show_acl(name: str, current: Caller("object-store:acl:show"), db: DB):
    b, acl = own_bucket(db, name, current), AclIn()
    for g in db.scalars(select(Grant).where(Grant.bucket_id == b.id).order_by(Grant.grantee)):
        grantees: Grantees = getattr(acl, g.permission)
        (grantees.projects if g.kind == "project" else grantees.users).append(g.grantee)
    return acl


@router.put("/buckets/{name}/acl")
def set_acl(name: str, payload: AclIn, current: Caller("object-store:acl:set"), db: DB):
    """Everybody the bucket is shared with, at once: who is not named has no access any more."""
    b = _locked(db, name, current)
    db.execute(delete(Grant).where(Grant.bucket_id == b.id))
    for permission, grantees in (("read", payload.read), ("write", payload.write)):
        for kind, ids in (("project", grantees.projects), ("user", grantees.users)):
            db.add_all(Grant(bucket_id=b.id, permission=permission, kind=kind, grantee=i) for i in set(ids))
    db.commit()
    return show_acl(b.id, current, db)


@router.delete("/buckets/{name}/acl", status_code=204)
def delete_acl(name: str, current: Caller("object-store:acl:set"), db: DB):
    db.execute(delete(Grant).where(Grant.bucket_id == _locked(db, name, current).id))
    db.commit()


@router.post("/buckets/{name}/signed-urls", status_code=201)
def create_signed_url(name: str, payload: SignIn, current: Caller("object-store:signed-url:create"), db: DB):
    """A URL that reads (GET, HEAD) or writes (PUT) one object without a login, for at most 7 days."""
    policy.check("object-store:object:get" if payload.method == "GET" else "object-store:object:put", current)
    urls, expires = _signed(db, own_bucket(db, name, current), payload.method, [payload.key], payload.expires_in)
    return {"url": urls[payload.key], "method": payload.method, "key": payload.key, "expires_at": datetime.fromtimestamp(expires, timezone.utc).isoformat()}


def _signed(db, b: Bucket, method: str, keys: list[str], seconds: int) -> tuple[dict[str, str], int]:
    base = public_base()
    if not base:
        raise HTTPException(status_code=503, detail="this service does not know its public address; set gateway_base_url in object-store-api.conf")
    if not b.signing_key:
        b = locked(db, b)
        b.signing_key = b.signing_key or signing.new_key()
    expires = int(time.time()) + seconds
    urls = {k: f"{base}/signed/{b.id}/{quote(checked_key(k), safe='/')}?expires={expires}&signature={signing.signature(b, method, k, expires)}" for k in keys}
    db.commit()   # not before: the key may be cancelled as soon as others see it
    return urls, expires


def _by_id(db, bucket_id: str) -> Bucket:
    if not (b := db.get(Bucket, bucket_id)):
        raise HTTPException(status_code=404, detail="bucket not found")
    return b


@router.post("/internal/buckets/{bucket_id}/signed-urls", dependencies=[InternalAuth])
def sign_for_service(bucket_id: str, payload: SignManyIn, db: DB):
    """For another service of CloudX, which checked its caller: database-api has the logs of a database in a bucket of the project."""
    return {"urls": _signed(db, _by_id(db, bucket_id), payload.method, payload.keys, payload.expires_in)[0]}


@router.post("/internal/buckets/{bucket_id}/delete-objects", status_code=204, dependencies=[InternalAuth])
def delete_for_service(bucket_id: str, payload: KeysIn, db: DB):
    b = locked(db, _by_id(db, bucket_id))
    for key in payload.keys:
        if obj := find_object(db, b, key):
            remove_object(db, b, obj)
    db.commit()


@router.delete("/internal/buckets/{bucket_id}", status_code=204, dependencies=[InternalAuth])
def delete_bucket_for_service(bucket_id: str, db: DB):
    """Only an empty one: what else is in it belongs to the project."""
    b = locked(db, _by_id(db, bucket_id))
    if in_use(db, b):
        raise HTTPException(status_code=409, detail="bucket is not empty")
    remove_bucket(db, b)
    db.commit()
    dns_names.unregister(f"bucket:{bucket_id}")


@router.delete("/buckets/{name}/signed-urls", status_code=204)
def revoke_signed_urls(name: str, current: Caller("object-store:signed-url:revoke"), db: DB):
    """Cancel every signed URL of the bucket: the next one is signed with a new key."""
    _locked(db, name, current).signing_key = None
    db.commit()


@router.get("/buckets/{name}/lifecycle")
def show_lifecycle(name: str, current: Caller("object-store:bucket:show"), db: DB):
    return {"rules": json.loads(own_bucket(db, name, current).lifecycle_json or "[]")}


@router.put("/buckets/{name}/lifecycle")
def set_lifecycle(name: str, payload: LifecycleIn, current: Caller("object-store:bucket:update"), db: DB):
    """All rules of the bucket at once. They are carried out within a few minutes, and then every hour."""
    rules = [r.model_dump() for r in payload.rules]
    b = _locked(db, name, current)
    b.lifecycle_json, b.lifecycle_at = json.dumps(rules) if rules else None, None
    db.commit()
    return {"rules": rules}


@router.delete("/buckets/{name}/lifecycle", status_code=204)
def delete_lifecycle(name: str, current: Caller("object-store:bucket:update"), db: DB):
    _locked(db, name, current).lifecycle_json = None
    db.commit()


@router.delete("/buckets/{name}")
def delete_bucket(name: str, current: Caller("object-store:bucket:delete"), db: DB, force: bool = False):
    b = _locked(db, name, current)
    if not force and in_use(db, b):
        raise HTTPException(status_code=409, detail="bucket is not empty: it has objects, old versions or unfinished uploads; delete them first, or use force=true "
                                                    "to delete them with it")
    bucket_id, name = b.id, b.name
    remove_bucket(db, b)
    db.commit()
    dns_names.unregister(f"bucket:{bucket_id}")
    return {"status": "deleted", "name": name}
