"""Buckets of a project."""
import json
import logging
import os
from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from shared import catalog, dns_names, domain_scope, policy
from sqlalchemy import select

from ..access import buckets_of, own_bucket, own_project
from ..db import DB
from ..models import Bucket, BucketType, Garbage, new_id, now
from ..schemas import BucketIn, BucketUpdateIn, LifecycleIn
from ..storage import backend_error, claim, driver_of, in_use, lock_bucket, release, remove_bucket, sharing
from .bucket_types import find_type

router = APIRouter()
log = logging.getLogger("object-store-api")

Caller = lambda action: Annotated[dict, Depends(policy.require(action))]   # noqa: E731


def endpoint_url(name: str) -> str | None:
    """Where the bucket's objects are for a reader: at the dashboard when GATEWAY_BASE_URL names it, else at the public address of this API."""
    gateway = os.getenv("GATEWAY_BASE_URL", "").strip().rstrip("/")
    if gateway:
        return f"{gateway}/storage/{name}/"
    try:
        return f"{catalog.url('object-store', 'public').rstrip('/')}/buckets/{name}/objects/"
    except catalog.CatalogError as exc:
        log.warning("no address for the buckets: %s", exc)
        return None


def bucket_out(b: Bucket, bt: BucketType | None = None) -> dict:
    out = {
        "id": b.id, "name": b.name, "project_id": b.project_id, "bucket_type_id": b.bucket_type_id, "visibility": b.visibility,
        "endpoint_url": endpoint_url(b.name), "status": b.status, "size_bytes": b.size_bytes, "object_count": b.object_count,
        "other_bytes": b.other_bytes, "versioning": b.versioning,
        "created_at": b.created_at.isoformat() if b.created_at else None,
    }
    if bt:
        out["bucket_type"] = {"id": bt.id, "name": bt.name, "driver": bt.driver}
    return out


def _locked(db, name: str, current: dict) -> Bucket:
    b = lock_bucket(db, own_bucket(db, name, current).id)
    if not b:
        raise HTTPException(status_code=404, detail="bucket not found")
    return b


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
    claim(db, slot_id)
    b = Bucket(id=bucket_id, name=payload.name, backend_name=f"cx-{bucket_id}", project_id=project_id, bucket_type_id=bt.id, visibility=payload.visibility)
    db.add(b)
    db.commit()
    dns_names.register(f"bucket:{b.id}", project_id, dns_names.bucket_fqdn(b.name, project_id, dns_names.base()), "A", [dns_names.public_address()])
    return bucket_out(b, bt)


@router.get("/buckets")
def list_buckets(current: Caller("object-store:bucket:list"), db: DB):
    return {"buckets": [bucket_out(b) for b in buckets_of(db, current)]}


@router.get("/buckets/{name}")
def show_bucket(name: str, current: Caller("object-store:bucket:show"), db: DB):
    b = own_bucket(db, name, current)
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
    db.commit()
    return bucket_out(b, db.get(BucketType, b.bucket_type_id))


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
