from fastapi import APIRouter, HTTPException
from shared.auth_middleware import CurrentUser
from sqlalchemy import func, select

from ..access import is_admin, require_owned, scope
from ..db import DB
from ..models import AddressScope, RbacPolicy, SubnetPool
from ..schemas import AddressScopeIn, AddressScopeUpdate
from ..serializers import get_by_ref

router = APIRouter()


def _scope_to_dict(item: AddressScope) -> dict:
    return {"id": item.id, "name": item.name, "ip_version": item.ip_version, "shared": item.shared,
            "project_id": item.project_id, "created_at": item.created_at.isoformat()}


def _owned(current: dict, db, ref: str) -> AddressScope:
    """The scope, for a change: only its project (or an admin) may touch it, even when it is shared."""
    item = require_owned(current, db, AddressScope, ref, "address scope")
    if not is_admin(current) and item.project_id != current.get("project_id"):
        raise HTTPException(status_code=403, detail="the address scope belongs to another project")
    return item


@router.post("/address-scopes", status_code=201)
def create_address_scope(payload: AddressScopeIn, current: CurrentUser, db: DB):
    if get_by_ref(db, AddressScope, payload.name, current=current):
        raise HTTPException(status_code=409, detail="address scope already exists")
    item = AddressScope(name=payload.name, ip_version=payload.ip_version, shared=payload.shared, project_id=current.get("project_id"))
    db.add(item)
    db.commit()
    db.refresh(item)
    return _scope_to_dict(item)


@router.get("/address-scopes")
def list_address_scopes(current: CurrentUser, db: DB):
    q = scope(select(AddressScope), AddressScope, current).order_by(AddressScope.created_at)
    return {"address_scopes": [_scope_to_dict(i) for i in db.scalars(q).all()]}


@router.get("/address-scopes/{ref}")
def show_address_scope(ref: str, current: CurrentUser, db: DB):
    return _scope_to_dict(require_owned(current, db, AddressScope, ref, "address scope"))


@router.put("/address-scopes/{ref}")
@router.patch("/address-scopes/{ref}")
def update_address_scope(ref: str, payload: AddressScopeUpdate, current: CurrentUser, db: DB):
    item = _owned(current, db, ref)
    if payload.name is not None and payload.name != item.name:
        if get_by_ref(db, AddressScope, payload.name, current=current):
            raise HTTPException(status_code=409, detail="address scope already exists")
        item.name = payload.name
    if payload.shared is not None:
        item.shared = payload.shared
    db.commit()
    return _scope_to_dict(item)


@router.delete("/address-scopes/{ref}", status_code=204)
def delete_address_scope(ref: str, current: CurrentUser, db: DB):
    item = _owned(current, db, ref)
    pools = db.scalar(select(func.count()).select_from(SubnetPool).where(SubnetPool.address_scope_id == item.id))
    if pools:
        raise HTTPException(status_code=409, detail=f"the address scope still has {pools} subnet pool(s)")
    for entry in db.scalars(select(RbacPolicy).where(RbacPolicy.object_type == "address_scope", RbacPolicy.object_id == item.id)):
        db.delete(entry)
    db.delete(item)
    db.commit()
