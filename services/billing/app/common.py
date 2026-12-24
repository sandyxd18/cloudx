"""Whose usage a caller may ask for, and which period."""
from datetime import datetime, timezone

from fastapi import HTTPException
from shared.domain import sees_all, visible_projects

from .models import utc


def visible_ids(user: dict, project_id: str | None, domain_id: str | None) -> list[str] | None:
    """Projects a listing may cover: None = all (system admin), else the caller's visible projects."""
    ids = visible_projects(user, domain_id)
    if ids is not None and project_id in ids:
        return [project_id]
    if ids is None and project_id:
        return [project_id]
    return ids


def domain_default(user: dict, domain_id: str | None, project_id: str | None) -> str | None:
    """A domain-scoped token (no project) asks about its own domain unless the request names a domain or project."""
    if domain_id is None and project_id is None and user.get("scope_type") == "domain":
        return user.get("domain_id")
    return domain_id


def may_use_domain(user: dict, domain_id: str) -> bool:
    """A domain's consolidated invoice ("domain:<id>") belongs to the system admin and that domain's own admin."""
    return user.get("role") == "admin" or (bool(user.get("domain_admin")) and domain_id == user.get("domain_id", "default"))


def asked_projects(user: dict, project_id: str | None, domain_id: str | None) -> list[str] | None:
    """The projects of a request, None = all. 403 for a project or domain that the caller does not see."""
    if project_id and domain_id:
        raise HTTPException(status_code=422, detail="project_id or domain_id, not both")
    if domain_id and not sees_domain(user, domain_id):
        raise HTTPException(status_code=403, detail="not a domain of yours")
    seen = visible_projects(user, domain_id)
    if project_id and seen is not None and project_id not in seen:
        raise HTTPException(status_code=403, detail="not a project of yours")
    return [project_id] if project_id else seen


def sees_domain(user: dict, domain_id: str) -> bool:
    return sees_all(user) or bool(user.get("domain_admin")) and domain_id == user.get("domain_id", "default")


def scope(user: dict, project_id: str | None) -> str | None:
    """Admin may pick any project (or None = all); others are pinned to their own."""
    if user.get("role") == "admin":
        return project_id
    return user.get("project_id") or "__none__"


def month_range(year: int, month: int) -> tuple[datetime, datetime]:
    if not 1 <= month <= 12:
        raise HTTPException(status_code=422, detail="month must be 1-12")
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    end = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=timezone.utc)
    return start, end


def period(year: int | None, month: int | None, start: datetime | None, end: datetime | None) -> tuple[datetime, datetime]:
    """The month, else from `start` (the first day of this month) until `end` (now)."""
    if (year is None) != (month is None):
        raise HTTPException(status_code=422, detail="year and month go together")
    if year is not None:
        return month_range(year, month)
    return utc(start) if start else this_month(), utc(end) if end else datetime.now(timezone.utc)


def this_month() -> datetime:
    return datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def finished_month(year: int, month: int) -> tuple[datetime, datetime]:
    start, end = month_range(year, month)
    if end > datetime.now(timezone.utc):
        raise HTTPException(status_code=422, detail=f"{year}-{month:02d} is not over yet; the summary shows the costs until now")
    return start, end
