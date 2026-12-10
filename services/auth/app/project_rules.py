"""auth-api's own source of per-project policy rules: its database (the other services ask /internal/.../policy)."""
from sqlalchemy import select

from . import db as _db
from .models import ProjectPolicyRule


def rules_of(session, project_id: str) -> dict[str, str]:
    rows = session.scalars(select(ProjectPolicyRule).where(ProjectPolicyRule.project_id == project_id))
    return {row.action: row.rule for row in rows}


def for_token(token: dict) -> dict[str, str]:
    """The rules of the token's project; {} for a token without a project (system, domain, internal)."""
    if token.get("sub") == "internal" or token.get("scope_type", "project") != "project" or not token.get("project_id"):
        return {}
    with _db.SessionLocal() as session:
        return rules_of(session, token["project_id"])
