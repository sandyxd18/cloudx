"""Who asks, and which load balancer, listener, pool or policy they mean: one of their own projects, else 404."""
from typing import Annotated

from fastapi import Depends, HTTPException
from pydantic import BaseModel, ValidationError
from shared import policy
from shared.auth_middleware import require_user_or_internal
from shared.domain import visible_projects
from shared.events import about
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import apply, peers
from .models import L7Policy, L7Rule, Listener, LoadBalancer, Pool

Caller = lambda action: Annotated[dict, Depends(policy.require(f"load-balancer:{action}"))]   # noqa: E731
Service = lambda action: Annotated[dict, Depends(policy.require(f"load-balancer:{action}", require_user_or_internal))]   # noqa: E731  also another service


def project_of(current: dict) -> str:
    return current.get("project_id") or current.get("tenant_id") or ""   # "" for a domain token: no fixed project


def visible(current: dict):
    """The condition for load balancers that the caller may see."""
    ids = visible_projects(current)
    return True if ids is None else LoadBalancer.project_id.in_(ids)


def lb_of(db: Session, current: dict, ref: str, change: bool = False) -> LoadBalancer:
    """By id, or by a name that only one has. `change`: locked until the commit, and 409 when it is being deleted."""
    lb = db.scalar(select(LoadBalancer).where(LoadBalancer.id == ref, visible(current)))
    if not lb:
        named = db.scalars(select(LoadBalancer).where(LoadBalancer.name == ref, visible(current)).limit(20)).all()
        named = [x for x in named if x.project_id == project_of(current)] or named
        if len(named) > 1:
            raise HTTPException(409, f"more than one load balancer is named {ref}; use the id")
        lb = named[0] if named else None
    if lb and change:
        lb = db.get(LoadBalancer, lb.id, with_for_update=True, populate_existing=True)
    if not lb:
        raise HTTPException(404, "load balancer not found")
    if change and lb.provisioning_status == "PENDING_DELETE":
        raise HTTPException(409, "the load balancer is being deleted")
    if change and not lb.vip_port_id:
        raise HTTPException(409, "the load balancer is still being created")
    return lb


def _part(db: Session, current: dict, model, ref: str, what: str, change: bool):
    """(the listener or pool, its load balancer)."""
    row = db.get(model, ref)
    if not row or not db.scalar(select(LoadBalancer.id).where(LoadBalancer.id == row.load_balancer_id, visible(current))):
        raise HTTPException(404, f"{what} not found")
    lb = lb_of(db, current, row.load_balancer_id, change)
    if change:
        row = db.get(model, ref, populate_existing=True)   # what the one before us made of it
        if not row:
            raise HTTPException(404, f"{what} not found")
    return row, lb


def listener_of(db: Session, current: dict, ref: str, change: bool = False) -> tuple[Listener, LoadBalancer]:
    return _part(db, current, Listener, ref, "listener", change)


def pool_of(db: Session, current: dict, ref: str, change: bool = False) -> tuple[Pool, LoadBalancer]:
    return _part(db, current, Pool, ref, "pool", change)


def policy_of(db: Session, current: dict, ref: str, change: bool = False) -> tuple[L7Policy, Listener, LoadBalancer]:
    row = db.get(L7Policy, ref)
    if not row:
        raise HTTPException(404, "l7 policy not found")
    try:
        ls, lb = listener_of(db, current, row.listener_id, change)
    except HTTPException as exc:
        if exc.status_code == 404:
            exc.detail = "l7 policy not found"
        raise
    return row, ls, lb


def rule_of(db: Session, current: dict, policy_ref: str, ref: str, change: bool = False) -> tuple[L7Rule, Listener, LoadBalancer]:
    pol, ls, lb = policy_of(db, current, policy_ref, change)
    rule = db.scalar(select(L7Rule).where(L7Rule.id == ref, L7Rule.policy_id == pol.id))
    if not rule:
        raise HTTPException(404, "l7 rule not found")
    return rule, ls, lb


def save(db: Session, lb: LoadBalancer, current: dict) -> None:
    """Store a change of what a load balancer does, and bring it there. When that fails the load balancer says so, and it is tried again."""
    apply.changed(lb)
    lb_id = lb.id
    event = {"id": lb_id, "name": lb.name, **about(lb.project_id, current)}
    db.commit()
    apply.one(lb_id)
    peers.publish_event("load_balancer.update", event)
    db.expire_all()


def changes(payload: BaseModel, *required: str) -> dict:
    """The fields that are in the request. null takes an option away, but not one of `required`."""
    given = payload.model_dump(exclude_unset=True)
    if nulls := [f for f in required if f in given and given[f] is None]:
        raise HTTPException(422, f"{', '.join(nulls)} cannot be null")
    return given


def valid(model: type[BaseModel], data: dict) -> BaseModel:
    try:
        return model(**data)
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_url=False, include_context=False, include_input=False)) from None
