from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from shared import policy
from shared.auth_middleware import CurrentUser
from sqlalchemy import select

from .. import limits_follow
from ..db import DB
from ..models import DISK_TYPES, Volume, VolumeType
from ..schemas import VolumeTypeIn, VolumeTypeUpdateIn

router = APIRouter()


BACKENDS = ("lvm", "ceph", "nfs")

# ── Volume Types ───────────────────────────────────────────────────────────────

def _vt_to_dict(vt: VolumeType) -> dict:
    return {c.name: getattr(vt, c.name) for c in vt.__table__.columns}


@router.post("/volume-types", status_code=201)
def create_volume_type(
    payload: VolumeTypeIn, _: Annotated[dict, Depends(policy.require("block-store:volume-type:create"))], db: DB
):
    if payload.disk_type not in DISK_TYPES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid disk_type '{payload.disk_type}'. Valid values: {', '.join(DISK_TYPES)}"
        )
    if payload.backend not in BACKENDS:
        raise HTTPException(status_code=400, detail=f"backend must be one of {', '.join(BACKENDS)}")
    if db.scalar(select(VolumeType).where(VolumeType.name == payload.name)):
        raise HTTPException(status_code=409, detail=f"volume type '{payload.name}' already exists")
    vt = VolumeType(**payload.model_dump())
    db.add(vt)
    db.commit()
    db.refresh(vt)
    return _vt_to_dict(vt)


@router.get("/volume-types")
def list_volume_types(db: DB, _: CurrentUser = None):
    return {"items": [_vt_to_dict(vt) for vt in db.scalars(select(VolumeType).order_by(VolumeType.name)).all()]}


@router.get("/volume-types/{ref}")
def show_volume_type(ref: str, _: CurrentUser, db: DB):
    vt = db.get(VolumeType, ref) or db.scalar(select(VolumeType).where(VolumeType.name == ref))
    if not vt:
        raise HTTPException(status_code=404, detail=f"volume type '{ref}' not found")
    return _vt_to_dict(vt)


@router.patch("/volume-types/{ref}")
def update_volume_type(
    ref: str,
    payload: VolumeTypeUpdateIn,
    _: Annotated[dict, Depends(policy.require("block-store:volume-type:update"))],
    db: DB,
):
    vt = db.get(VolumeType, ref) or db.scalar(select(VolumeType).where(VolumeType.name == ref))
    if not vt:
        raise HTTPException(status_code=404, detail=f"volume type '{ref}' not found")
    before = {k: getattr(vt, k) for k in limits_follow.LIMITS}
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(vt, field, value)
    db.commit()
    db.refresh(vt)
    if any(getattr(vt, k) != before[k] for k in limits_follow.LIMITS):
        limits_follow.propagate(db, vt)  # volumes attached now follow the type; the rest take it at their next attach
    return _vt_to_dict(vt)


@router.delete("/volume-types/{ref}")
def delete_volume_type(
    ref: str, _: Annotated[dict, Depends(policy.require("block-store:volume-type:delete"))], db: DB
):
    vt = db.get(VolumeType, ref) or db.scalar(select(VolumeType).where(VolumeType.name == ref))
    if not vt:
        raise HTTPException(status_code=404, detail=f"volume type '{ref}' not found")
    in_use = db.scalar(select(Volume).where(Volume.volume_type == vt.name))
    if in_use:
        raise HTTPException(status_code=409, detail=f"volume type '{vt.name}' is in use by existing volumes")
    db.delete(vt)
    db.commit()
    return {"status": "deleted", "name": vt.name}
