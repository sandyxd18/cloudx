"""Who asks: the policy action of a route, and the project of the token."""
from typing import Annotated

from fastapi import Depends, HTTPException
from shared import policy
from shared.auth_middleware import require_user_or_internal

Caller = lambda action: Annotated[dict, Depends(policy.require(f"messaging:{action}"))]   # noqa: E731
Service = lambda action: Annotated[dict, Depends(policy.require(f"messaging:{action}", require_user_or_internal))]   # noqa: E731  also a service for a project: alarms


def own_project(current: dict) -> str:
    return current.get("project_id") or current.get("tenant_id") or ""   # "" for a domain token


def project_of(current: dict) -> str:
    project = own_project(current)
    if not project:
        raise HTTPException(403, "Use a token of a project")
    return project
