
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from shared import policy as policy_rules  # `policy` is a local name in this module
from shared.auth_middleware import CurrentUser
from sqlalchemy import func, select

from .. import qos_ovn
from ..db import DB
from ..models import FloatingIP, Network, Port, QosBandwidthLimitRule, QosDscpRule, QosPolicy, RbacPolicy, Router
from ..schemas import QosBwLimitRuleIn, QosDscpRuleIn, QosPolicyIn
from ..access import require_owned, scope
from ..serializers import get_by_ref

router = APIRouter()

def _qos_to_dict(policy: QosPolicy, rules: list, dscp_rules: list = ()) -> dict:
    return {
        "id": policy.id,
        "name": policy.name,
        "description": policy.description,
        "shared": policy.shared,
        "project_id": policy.project_id,
        "rules": [
            {
                "id": r.id,
                "max_kbps": r.max_kbps,
                "max_burst_kbps": r.max_burst_kbps,
                "direction": r.direction,
                "type": "bandwidth_limit",
            }
            for r in rules
        ] + [{"id": r.id, "dscp_mark": r.dscp_mark, "type": "dscp_marking"} for r in dscp_rules],
        "created_at": policy.created_at.isoformat(),
    }


def _policy(db, current: dict, ref: str) -> QosPolicy:
    """The policy by id or name, as the caller sees it."""
    return require_owned(current, db, QosPolicy, ref, "QoS policy")


def _own_policy(db, current: dict, ref: str) -> QosPolicy:
    """The policy to change: a project sees the shared policies of others, but only the owner or an admin edits them."""
    policy = _policy(db, current, ref)
    if current.get("role") != "admin" and policy.project_id != current.get("project_id"):
        raise HTTPException(status_code=403, detail="only the owner of the policy or an admin may change it")
    return policy


def _drop_rbac_entries(db, object_type: str, object_id: str) -> None:
    for entry in db.scalars(select(RbacPolicy).where(RbacPolicy.object_type == object_type, RbacPolicy.object_id == object_id)):
        db.delete(entry)


def _policy_dict(db, policy: QosPolicy) -> dict:
    bandwidth = db.scalars(select(QosBandwidthLimitRule).where(QosBandwidthLimitRule.qos_policy_id == policy.id)).all()
    dscp = db.scalars(select(QosDscpRule).where(QosDscpRule.qos_policy_id == policy.id)).all()
    return _qos_to_dict(policy, bandwidth, dscp)


@router.post("/qos/policies", status_code=201)
def create_qos_policy(payload: QosPolicyIn, current: CurrentUser, db: DB):
    if get_by_ref(db, QosPolicy, payload.name, current=current):
        raise HTTPException(status_code=409, detail="QoS policy already exists")
    policy = QosPolicy(**payload.model_dump(), project_id=current.get("project_id"))
    db.add(policy)
    db.commit()
    db.refresh(policy)
    return _qos_to_dict(policy, [])

@router.get("/qos/policies")
def list_qos_policies(current: CurrentUser, db: DB):
    q = scope(select(QosPolicy), QosPolicy, current)
    return {"policies": [_policy_dict(db, p) for p in db.scalars(q).all()]}

@router.get("/qos/policies/{policy_id}")
def show_qos_policy(policy_id: str, current: CurrentUser, db: DB):
    return _policy_dict(db, _policy(db, current, policy_id))

@router.delete("/qos/policies/{policy_id}", status_code=204)
def delete_qos_policy(
    policy_id: str,
    current: Annotated[dict, Depends(policy_rules.require("networking:qos-policy:delete"))],
    db: DB,
):
    policy = _own_policy(db, current, policy_id)
    used = [(db.scalar(select(func.count()).select_from(model).where(model.qos_policy_id == policy.id)), label)
            for model, label in ((Port, "port(s)"), (Network, "network(s)"), (FloatingIP, "floating IP(s)"), (Router, "router(s)"))]
    used = [f"{n} {label}" for n, label in used if n]
    if used:
        raise HTTPException(status_code=409, detail=f"QoS policy is used by {', '.join(used)}; detach it first")
    for model in (QosBandwidthLimitRule, QosDscpRule):  # SQLite does not cascade without foreign keys on
        for rule in db.scalars(select(model).where(model.qos_policy_id == policy.id)):
            db.delete(rule)
    _drop_rbac_entries(db, "qos_policy", policy.id)
    db.delete(policy)
    db.commit()

@router.post("/qos/policies/{policy_id}/bandwidth_limit_rules", status_code=201)
def create_bw_limit_rule(policy_id: str, payload: QosBwLimitRuleIn, current: CurrentUser, db: DB):
    policy_id = _own_policy(db, current, policy_id).id
    rule = QosBandwidthLimitRule(
        qos_policy_id=policy_id,
        max_kbps=payload.max_kbps,
        max_burst_kbps=payload.max_burst_kbps,
        direction=payload.direction,
    )
    db.add(rule)
    db.flush()
    qos_ovn.apply_policy_users(db, policy_id)  # before the commit: when OVN refuses, the rule is not stored either
    db.commit()
    db.refresh(rule)
    return {
        "id": rule.id, "max_kbps": rule.max_kbps,
        "max_burst_kbps": rule.max_burst_kbps, "direction": rule.direction,
    }

@router.delete("/qos/policies/{policy_id}/bandwidth_limit_rules/{rule_id}", status_code=204)
def delete_bw_limit_rule(policy_id: str, rule_id: str, current: CurrentUser, db: DB):
    policy_id = _own_policy(db, current, policy_id).id
    rule = db.get(QosBandwidthLimitRule, rule_id)
    if not rule or rule.qos_policy_id != policy_id:
        raise HTTPException(status_code=404, detail="rule not found")
    db.delete(rule)
    db.flush()
    qos_ovn.apply_policy_users(db, policy_id)
    db.commit()

@router.post("/qos/policies/{policy_id}/dscp_marking_rules", status_code=201)
def create_dscp_rule(policy_id: str, payload: QosDscpRuleIn, current: CurrentUser, db: DB):
    policy_id = _own_policy(db, current, policy_id).id
    if db.scalar(select(QosDscpRule).where(QosDscpRule.qos_policy_id == policy_id)):
        raise HTTPException(status_code=409, detail="the policy already has a DSCP marking rule")
    rule = QosDscpRule(qos_policy_id=policy_id, dscp_mark=payload.dscp_mark)
    db.add(rule)
    db.flush()
    qos_ovn.apply_policy_users(db, policy_id)
    db.commit()
    db.refresh(rule)
    return {"id": rule.id, "dscp_mark": rule.dscp_mark, "type": "dscp_marking"}

@router.delete("/qos/policies/{policy_id}/dscp_marking_rules/{rule_id}", status_code=204)
def delete_dscp_rule(policy_id: str, rule_id: str, current: CurrentUser, db: DB):
    policy_id = _own_policy(db, current, policy_id).id
    rule = db.get(QosDscpRule, rule_id)
    if not rule or rule.qos_policy_id != policy_id:
        raise HTTPException(status_code=404, detail="rule not found")
    db.delete(rule)
    db.flush()
    qos_ovn.apply_policy_users(db, policy_id)
    db.commit()
