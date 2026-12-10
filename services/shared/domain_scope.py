"""What a domain-scoped token may do outside auth-api.

Such a token has no project (`project_id == ""`). Services accept it for reading, changing and deleting resources in
the projects of its domain (they already narrow by shared.domain.visible_projects), but creating needs a project:

1. `refuse_create`: a POST or PUT on a route without a path parameter (a collection) is a 400.
2. `install`: a flush that would write a new row whose `project_id` is "" is a 400, wherever the create comes from
   (sub-collections, PUT that creates, calls forwarded with X-Caller-Claims). `None` stays allowed: rows without an
   owner on purpose (flavors, public images) use None, never "".
"""
from fastapi import HTTPException, Request
from sqlalchemy import event
from sqlalchemy.orm import Session

CREATE_REFUSED = "creating a resource needs a project-scoped token"
_CREATING = {"POST", "PUT"}


def refuse_create(request: Request) -> None:
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if request.method in _CREATING and path is not None and "{" not in path:
        raise HTTPException(status_code=400, detail=CREATE_REFUSED)


def _no_ownerless_rows(session, flush_context, instances) -> None:
    for obj in session.new:
        if getattr(obj, "project_id", None) == "":
            raise HTTPException(status_code=400, detail=CREATE_REFUSED)


def install(session_cls=Session) -> None:
    if not event.contains(session_cls, "before_flush", _no_ownerless_rows):
        event.listen(session_cls, "before_flush", _no_ownerless_rows)
