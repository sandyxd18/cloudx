"""Bucket types: the storage backends an admin offers."""
import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from shared import policy
from shared.auth_middleware import CurrentUser
from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from ..db import DB
from ..models import Bucket, BucketType, Garbage
from ..schemas import BucketTypeIn, BucketTypeUpdate
from ..storage import driver_of
from ..sweeper import collect_garbage

router = APIRouter(prefix="/admin/bucket-types")

SECRETS = {"secret_key"}
HIDDEN = "********"


def find_type(db: Session, ref: str) -> BucketType | None:
    rows = db.scalars(select(BucketType).where(or_(BucketType.id == ref, BucketType.name == ref))).all()
    return next((r for r in rows if r.id == ref), rows[0] if rows else None)


def _type_or_404(db: Session, ref: str) -> BucketType:
    bt = find_type(db, ref)
    if not bt:
        raise HTTPException(status_code=404, detail="bucket type not found")
    return bt


def _out(bt: BucketType, admin: bool) -> dict:
    config = json.loads(bt.config or "{}") if admin else {}
    return {"id": bt.id, "name": bt.name, "driver": bt.driver, "config": {k: HIDDEN if k in SECRETS else v for k, v in config.items()},
            "description": bt.description, "is_default": bt.is_default}


def _check_config(bt: BucketType) -> None:
    try:
        driver_of(bt)
    except KeyError as exc:
        raise HTTPException(status_code=400, detail=f"the {bt.driver} driver needs the setting {exc.args[0]}")
    except (ValueError, TypeError, OSError) as exc:
        raise HTTPException(status_code=400, detail=f"the settings are not usable: {exc}")


def _only_default(db: Session, bt: BucketType) -> None:
    db.execute(update(BucketType).where(BucketType.id != bt.id).values(is_default=False))
    bt.is_default = True


@router.post("", status_code=201)
def create_bucket_type(payload: BucketTypeIn, _: Annotated[dict, Depends(policy.require("object-store:bucket-type:create"))], db: DB):
    if db.query(BucketType).filter_by(name=payload.name).first():
        raise HTTPException(status_code=409, detail="bucket type already exists")
    bt = BucketType(name=payload.name, driver=payload.driver, config=json.dumps(payload.config), description=payload.description, is_default=False)
    _check_config(bt)
    first = db.scalar(select(BucketType.id).limit(1)) is None
    db.add(bt)
    db.flush()
    if payload.is_default or first:
        _only_default(db, bt)
    db.commit()
    return _out(bt, True)


@router.get("")
def list_bucket_types(current: CurrentUser, db: DB):
    admin = current.get("role") == "admin"
    return {"bucket_types": [_out(bt, admin) for bt in db.scalars(select(BucketType).order_by(BucketType.created_at))]}


@router.get("/{ref}")
def show_bucket_type(ref: str, current: CurrentUser, db: DB):
    return _out(_type_or_404(db, ref), current.get("role") == "admin")


@router.patch("/{ref}")
def update_bucket_type(ref: str, payload: BucketTypeUpdate, _: Annotated[dict, Depends(policy.require("object-store:bucket-type:update"))], db: DB):
    bt = _type_or_404(db, ref)
    if payload.config is not None:
        config = json.loads(bt.config or "{}")
        for k, v in payload.config.items():
            if v is None:
                config.pop(k, None)
            elif not (k in SECRETS and v == HIDDEN):   # what was shown, sent back
                config[k] = v
        bt.config = json.dumps(config)
        with db.no_autoflush:
            _check_config(bt)
    if "description" in payload.model_fields_set:
        bt.description = payload.description
    if payload.is_default:
        _only_default(db, bt)
    elif payload.is_default is False:
        bt.is_default = False
    db.commit()
    return _out(bt, True)


@router.delete("/{ref}", status_code=204)
def delete_bucket_type(ref: str, _: Annotated[dict, Depends(policy.require("object-store:bucket-type:delete"))], db: DB, force: bool = False):
    bt = _type_or_404(db, ref)
    if db.query(Bucket).filter_by(bucket_type_id=bt.id).first():
        raise HTTPException(status_code=409, detail="bucket type still in use")
    type_id = bt.id
    while collect_garbage(db, ignore_grace=True, bucket_type_id=type_id):   # what its deleted buckets left
        pass
    if force:
        db.execute(delete(Garbage).where(Garbage.bucket_type_id == type_id))
    elif db.query(Garbage).filter_by(bucket_type_id=type_id).first():
        raise HTTPException(status_code=409, detail="the backend still holds content of deleted buckets and could not delete it; "
                                                    "try again later, or use force=true to leave it there")
    db.execute(delete(BucketType).where(BucketType.id == type_id))
    db.commit()
