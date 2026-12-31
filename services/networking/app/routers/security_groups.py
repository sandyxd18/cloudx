from typing import Annotated
import ipaddress

from fastapi import APIRouter, Depends, HTTPException
from shared import policy
from shared.auth_middleware import AdminOrInternal, CurrentUser, UserOrInternal, require_user_or_internal
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import lb_ports, ovn_cli
from ..access import can_see, own, require_changeable, require_owned, scope
from ..db import DB
from ..quota import check_quota
from ..ipam import parse_id_list
from ..models import Port, RbacPolicy, SecurityGroup, SecurityGroupRule, now
from ..ovn_cli import (
    acl_match,
    acl_priority,
    apply_security_group_acls,
    ensure_security_group_port_group,
    port_group_name,
)
from ..schemas import SecurityGroupIn, SecurityGroupRuleIn
from ..serializers import get_by_ref, obj_to_dict, require_by_ref, sg_to_os_dict

router = APIRouter()


def _ports_in(db: Session, group: SecurityGroup, current: dict, enforced_only: bool = False) -> tuple[list[Port], int]:
    """The ports with the group: those the caller can see, and the number of the others (a shared group is on ports of
    other projects, whose names and ids are not the caller's business)."""
    ports = [p for p in db.scalars(select(Port).where(Port.security_group_ids.contains(group.id)).order_by(Port.created_at)).all()
             if group.id in parse_id_list(p.security_group_ids) and (p.port_security_enabled or not enforced_only)]
    seen = [p for p in ports if can_see(current, p)]
    return seen, len(ports) - len(seen)


@router.post("/security-groups", status_code=201)
def create_security_group(payload: SecurityGroupIn, current: Annotated[dict, Depends(policy.require("networking:security-group:create", require_user_or_internal))], db: DB):
    if get_by_ref(db, SecurityGroup, payload.name, current=current):
        raise HTTPException(status_code=409, detail="security-group already exists")
    check_quota(db, current.get("project_id"), SecurityGroup, "security_groups")
    group = SecurityGroup(name=payload.name, description=payload.description, project_id=current.get("project_id"))
    db.add(group)
    db.flush()
    apply_security_group_acls(db, group)   # before the commit, here and below: what OVN does not take is not stored
    db.commit()
    db.refresh(group)
    return obj_to_dict(group)

PRESET_SECURITY_GROUPS = {
    "ssh": {
        "name": "SSH Only",
        "description": "Allow inbound SSH (port 22) traffic from anywhere",
        "rules": [
            {"direction": "ingress", "protocol": "tcp", "port_min": 22, "port_max": 22, "remote_ip_prefix": "0.0.0.0/0"}
        ],
    },
    "web": {
        "name": "Web Server (HTTP/HTTPS)",
        "description": "Allow inbound HTTP (80) and HTTPS (443) traffic",
        "rules": [
            {"direction": "ingress", "protocol": "tcp", "port_min": 80, "port_max": 80, "remote_ip_prefix": "0.0.0.0/0"},
            {"direction": "ingress", "protocol": "tcp", "port_min": 443, "port_max": 443, "remote_ip_prefix": "0.0.0.0/0"},
        ],
    },
    "db": {
        "name": "Database Server (MySQL/PostgreSQL)",
        "description": "Allow inbound MySQL (3306) and PostgreSQL (5432) traffic",
        "rules": [
            {"direction": "ingress", "protocol": "tcp", "port_min": 3306, "port_max": 3306, "remote_ip_prefix": "0.0.0.0/0"},
            {"direction": "ingress", "protocol": "tcp", "port_min": 5432, "port_max": 5432, "remote_ip_prefix": "0.0.0.0/0"},
        ],
    },
    "ping": {
        "name": "Ping / ICMP",
        "description": "Allow inbound ICMP ping requests",
        "rules": [
            {"direction": "ingress", "protocol": "icmp", "port_min": None, "port_max": None, "remote_ip_prefix": "0.0.0.0/0"},
        ],
    },
    "all-traffic": {
        "name": "All Traffic",
        "description": "Allow all inbound TCP, UDP, and ICMP traffic",
        "rules": [
            {"direction": "ingress", "protocol": "any", "port_min": None, "port_max": None, "remote_ip_prefix": "0.0.0.0/0"},
        ],
    },
}

@router.get("/security-groups/presets")
def get_security_group_presets(current: CurrentUser):
    return {"presets": PRESET_SECURITY_GROUPS}

@router.post("/security-groups/{ref}/apply-preset")
def apply_security_group_preset(ref: str, payload: dict, current: CurrentUser, db: DB):
    preset_key = payload.get("preset")
    if not preset_key or preset_key not in PRESET_SECURITY_GROUPS:
        raise HTTPException(status_code=400, detail=f"Invalid preset key '{preset_key}'. Allowed: {list(PRESET_SECURITY_GROUPS.keys())}")

    group = require_changeable(current, db, SecurityGroup, ref, "security-group")
    lb_ports.require_unmanaged(group)
    preset = PRESET_SECURITY_GROUPS[preset_key]
    created_rules = []

    for rule_def in preset["rules"]:
        rule = SecurityGroupRule(
            security_group_id=group.id,
            direction=rule_def.get("direction", "ingress"),
            ethertype="IPv4",
            protocol=rule_def.get("protocol", "tcp"),
            port_min=str(rule_def["port_min"]) if rule_def.get("port_min") is not None else None,
            port_max=str(rule_def.get("port_max", rule_def.get("port_min"))) if rule_def.get("port_min") is not None else None,
            remote_ip_prefix=rule_def.get("remote_ip_prefix", "0.0.0.0/0"),
            action="allow",
        )
        db.add(rule)
        created_rules.append(rule)

    group.updated_at = now()
    db.flush()
    apply_security_group_acls(db, group)
    db.commit()
    return {"status": "applied", "preset": preset_key, "rules_added": len(created_rules)}

@router.get("/security-groups")
def list_security_groups(current: CurrentUser, db: DB):
    return {"items": [sg_to_os_dict(db, group, current, include_rules=False) for group in db.scalars(scope(select(SecurityGroup), SecurityGroup, current).order_by(SecurityGroup.created_at)).all()]}

@router.get("/security-groups/{ref}")
def show_security_group(ref: str, current: UserOrInternal, db: DB):
    group = require_owned(current, db, SecurityGroup, ref, "security-group")
    return sg_to_os_dict(db, group, current, include_rules=True)

@router.delete("/security-groups/{ref}")
def delete_security_group(ref: str, current: Annotated[dict, Depends(policy.require("networking:security-group:delete", require_user_or_internal))], db: DB):
    group = require_changeable(current, db, SecurityGroup, ref, "security-group")
    lb_ports.require_unmanaged(group)
    seen, others = _ports_in(db, group, current)
    if seen or others:
        who = [p.name for p in seen] + ([f"{others} port{'s' if others > 1 else ''} of other projects"] if others else [])
        raise HTTPException(status_code=409, detail=f"security-group is still attached to ports: {', '.join(who)}")
    for rule in db.scalars(select(SecurityGroupRule).where(SecurityGroupRule.security_group_id == group.id)).all():
        db.delete(rule)
    for entry in db.scalars(select(RbacPolicy).where(RbacPolicy.object_type == "security_group", RbacPolicy.object_id == group.id)):
        db.delete(entry)
    pg = port_group_name(group.id)
    # pg-del has no --if-exists, so look first; a real failure must surface instead of leaving an orphan port group
    if ovn_cli.ovn("--format=list", "--columns=name", "find", "port_group", f"name={pg}", check=False):
        ovn_cli.ovn("pg-del", pg)
    db.delete(group)
    db.commit()
    return {"status": "deleted", "id": group.id, "name": group.name}

@router.post("/security-groups/{ref}/rules", status_code=201)
def create_security_group_rule(ref: str, payload: SecurityGroupRuleIn, current: Annotated[dict, Depends(policy.require("networking:security-group-rule:create", require_user_or_internal))], db: DB):
    group = require_changeable(current, db, SecurityGroup, ref, "security-group")
    lb_ports.require_unmanaged(group)
    if payload.direction not in {"ingress", "egress"}:
        raise HTTPException(status_code=400, detail="direction must be ingress or egress")
    if payload.protocol not in {"tcp", "udp", "icmp", "any"}:
        raise HTTPException(status_code=400, detail="protocol must be tcp, udp, icmp, or any")
    if payload.ethertype not in {"IPv4", "IPv6"}:
        raise HTTPException(status_code=400, detail="ethertype must be IPv4 or IPv6")
    if payload.remote_ip_prefix:
        try:
            version = ipaddress.ip_network(payload.remote_ip_prefix, strict=False).version
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if version != (6 if payload.ethertype == "IPv6" else 4):
            raise HTTPException(status_code=400, detail="remote_ip_prefix does not match ethertype")
    rule = SecurityGroupRule(
        security_group_id=group.id,
        direction=payload.direction,
        ethertype=payload.ethertype,
        protocol=payload.protocol,
        port_min=str(payload.port_min) if payload.port_min is not None else None,
        port_max=str(payload.port_max or payload.port_min) if payload.port_min is not None else None,
        remote_ip_prefix=payload.remote_ip_prefix,
        remote_group_id=payload.remote_group_id,
        action=payload.action,
    )
    db.add(rule)
    group.updated_at = now()
    db.flush()
    apply_security_group_acls(db, group)
    db.commit()
    db.refresh(rule)
    return obj_to_dict(rule)

@router.get("/security-groups/{ref}/rules")
def list_security_group_rules(ref: str, current: CurrentUser, db: DB):
    group = require_owned(current, db, SecurityGroup, ref, "security-group")
    return {"items": [obj_to_dict(rule) for rule in db.scalars(select(SecurityGroupRule).where(SecurityGroupRule.security_group_id == group.id).order_by(SecurityGroupRule.created_at)).all()]}

@router.delete("/security-group-rules/{rule_id}")
def delete_security_group_rule(rule_id: str, current: Annotated[dict, Depends(policy.require("networking:security-group-rule:delete", require_user_or_internal))], db: DB):
    rule = require_by_ref(db, SecurityGroupRule, rule_id, "security-group-rule")
    group = db.get(SecurityGroup, rule.security_group_id)
    if group:
        own(current, group, "security-group-rule")
        require_changeable(current, db, SecurityGroup, group.id, "security-group")
        lb_ports.require_unmanaged(group)
    db.delete(rule)
    if group:
        group.updated_at = now()
        db.flush()
        apply_security_group_acls(db, group)
    db.commit()
    return {"status": "deleted", "id": rule_id}

@router.get("/security-groups/{ref}/ovn")
def security_group_ovn_show(ref: str, current: CurrentUser, db: DB):
    group = require_owned(current, db, SecurityGroup, ref, "security-group")
    pg = ensure_security_group_port_group(group)
    seen, others = _ports_in(db, group, current, enforced_only=True)
    rules = db.scalars(select(SecurityGroupRule).where(SecurityGroupRule.security_group_id == group.id).order_by(SecurityGroupRule.created_at)).all()
    translated = [
        {
            "rule_id": rule.id,
            "direction": "to-lport" if rule.direction == "ingress" else "from-lport",
            "priority": acl_priority(rule),
            "match": acl_match(group.id, rule),
            "action": "allow-related" if rule.action == "allow" else rule.action,
        }
        for rule in rules
    ]
    translated.append({"rule_id": "default-drop-ingress", "direction": "to-lport", "priority": "1001", "match": f"outport == @{pg} && ip4", "action": "drop"})
    return {"security_group": obj_to_dict(group), "port_group": pg, "member_ports": [p.ovn_name for p in seen], "other_projects_ports": others,
            "translated_rules": translated}

@router.get("/ovn/show")
def ovn_show(_: AdminOrInternal):
    """The switches, routers, ports and addresses of every project."""
    return {"output": ovn_cli.ovn("show")}
