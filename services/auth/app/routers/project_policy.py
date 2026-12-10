"""Per-project policy rules (see shared.policy): they narrow the effective rule of an action for one project."""
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from shared import policy
from shared.auth_middleware import InternalAuth
from shared.policy_rules import RuleError

from ..db import DB
from ..deps import CurrentUser, gate
from ..lookups import _scoped_project
from ..models import Project, ProjectPolicyRule, utcnow
from ..project_rules import rules_of

router = APIRouter()

MAX_RULE_CHARS = 2000


class ProjectRuleIn(BaseModel):
    rule: str = Field(max_length=MAX_RULE_CHARS)


def _readable_project(db, ref: str, current: dict) -> Project:
    p = _scoped_project(db, ref, current)
    if current.get("role") != "admin" and not current.get("domain_admin") and current.get("project_id") != p.id:
        raise HTTPException(status_code=404, detail="project not found")
    return p


@router.get("/projects/{ref}/policy")
def list_project_policy(ref: str, current: CurrentUser, db: DB):
    """The project's rules: for admins, the domain admin of its domain and the project's own members."""
    p = _readable_project(db, ref, current)
    return {"project_id": p.id, "rules": rules_of(db, p.id)}


@router.put("/projects/{ref}/policy/{action}", dependencies=[gate("identity:project-policy:set")])
def set_project_policy(ref: str, action: str, payload: ProjectRuleIn, current: CurrentUser, db: DB):
    p = _scoped_project(db, ref, current)
    try:
        policy.validate_project_rule(action, payload.rule)
    except KeyError:
        raise HTTPException(status_code=400, detail=f"unknown action {action!r}") from None
    except RuleError as e:
        raise HTTPException(status_code=400, detail=f"invalid rule: {e}") from None
    row = db.get(ProjectPolicyRule, (p.id, action)) or ProjectPolicyRule(project_id=p.id, action=action)
    row.rule, row.updated_by, row.updated_at = payload.rule, current.get("sub"), utcnow()
    db.merge(row)
    db.commit()
    return {"project_id": p.id, "action": action, "rule": payload.rule}


@router.delete("/projects/{ref}/policy/{action}", status_code=204, dependencies=[gate("identity:project-policy:delete")])
def delete_project_policy(ref: str, action: str, current: CurrentUser, db: DB):
    p = _scoped_project(db, ref, current)
    row = db.get(ProjectPolicyRule, (p.id, action))
    if row is None:
        raise HTTPException(status_code=404, detail="no rule for this action in this project")
    db.delete(row)
    db.commit()


@router.get("/internal/projects/{project_id}/policy", dependencies=[InternalAuth])
def internal_project_policy(project_id: str, db: DB):
    """For shared.project_policy in the other services; an unknown project has no rules."""
    return {"rules": rules_of(db, project_id)}
