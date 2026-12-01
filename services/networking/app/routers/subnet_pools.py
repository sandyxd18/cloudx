from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from shared import policy
from shared.auth_middleware import CurrentUser
from sqlalchemy import func, select

from ..access import is_admin, require_owned, scope
from ..db import DB
from ..models import AddressScope, RbacPolicy, Subnet, SubnetPool
from ..pools import check_scope_membership, parse_prefixes, pool_ip_version, pool_prefixes
from ..schemas import SubnetPoolIn, SubnetPoolUpdate
from ..serializers import get_by_ref

router = APIRouter()

def _pool_to_dict(pool: SubnetPool) -> dict:
    return {
        "id": pool.id,
        "name": pool.name,
        "prefixes": pool.prefixes.split(",") if pool.prefixes else [],
        "ip_version": pool_ip_version(pool),
        "default_prefixlen": pool.default_prefixlen,
        "min_prefixlen": pool.min_prefixlen,
        "max_prefixlen": pool.max_prefixlen,
        "shared": pool.shared,
        "address_scope_id": pool.address_scope_id,
        "project_id": pool.project_id,
        "created_at": pool.created_at.isoformat(),
    }

@router.post("/subnetpools", status_code=201)
def create_subnet_pool(payload: SubnetPoolIn, current: CurrentUser, db: DB):
    if get_by_ref(db, SubnetPool, payload.name, current=current):
        raise HTTPException(status_code=409, detail="subnet pool already exists")
    prefixes = parse_prefixes(payload.prefixes)
    address_scope = require_owned(current, db, AddressScope, payload.address_scope_id, "address scope") if payload.address_scope_id else None
    if address_scope:
        check_scope_membership(db, address_scope, prefixes)
    pool = SubnetPool(
        name=payload.name,
        prefixes=",".join(str(n) for n in prefixes),
        default_prefixlen=payload.default_prefixlen,
        min_prefixlen=payload.min_prefixlen,
        max_prefixlen=payload.max_prefixlen,
        shared=payload.shared,
        address_scope_id=address_scope.id if address_scope else None,
        project_id=current.get("project_id"),
    )
    db.add(pool)
    db.commit()
    db.refresh(pool)
    return _pool_to_dict(pool)

@router.get("/subnetpools")
def list_subnet_pools(current: CurrentUser, db: DB):
    q = scope(select(SubnetPool), SubnetPool, current)
    return {"subnet_pools": [_pool_to_dict(p) for p in db.scalars(q).all()]}

@router.get("/subnetpools/{pool_id}")
def show_subnet_pool(pool_id: str, current: CurrentUser, db: DB):
    return _pool_to_dict(require_owned(current, db, SubnetPool, pool_id, "subnet pool"))

@router.put("/subnetpools/{pool_id}")
@router.patch("/subnetpools/{pool_id}")
def update_subnet_pool(pool_id: str, payload: SubnetPoolUpdate, current: CurrentUser, db: DB):
    pool = require_owned(current, db, SubnetPool, pool_id, "subnet pool")
    if not is_admin(current) and pool.project_id != current.get("project_id"):
        raise HTTPException(status_code=403, detail="the subnet pool belongs to another project")
    if "address_scope_id" in payload.model_fields_set:
        if db.scalar(select(func.count()).select_from(Subnet).where(Subnet.subnetpool_id == pool.id)):
            raise HTTPException(status_code=409, detail="the pool has subnets; its address scope can no longer change")
        address_scope = require_owned(current, db, AddressScope, payload.address_scope_id, "address scope") if payload.address_scope_id else None
        if address_scope:
            check_scope_membership(db, address_scope, pool_prefixes(pool), exclude_pool_id=pool.id)
        pool.address_scope_id = address_scope.id if address_scope else None
    db.commit()
    return _pool_to_dict(pool)

@router.delete("/subnetpools/{pool_id}", status_code=204)
def delete_subnet_pool(
    pool_id: str,
    current: Annotated[dict, Depends(policy.require("networking:subnet-pool:delete"))],
    db: DB,
):
    pool = require_owned(current, db, SubnetPool, pool_id, "subnet pool")
    if not is_admin(current) and pool.project_id != current.get("project_id"):
        raise HTTPException(status_code=403, detail="the subnet pool belongs to another project")
    subnets = db.scalar(select(func.count()).select_from(Subnet).where(Subnet.subnetpool_id == pool.id))
    if subnets:
        raise HTTPException(status_code=409, detail=f"the subnet pool still has {subnets} subnet(s)")
    for entry in db.scalars(select(RbacPolicy).where(RbacPolicy.object_type == "subnetpool", RbacPolicy.object_id == pool.id)):
        db.delete(entry)
    db.delete(pool)
    db.commit()
