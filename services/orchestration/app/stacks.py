"""Heat-like stacks: /stacks CRUD, preview, resources, events, outputs, suspend/resume.

Create/update/delete answer 202 and run in a background thread of the API process, using the caller's own token.
A run shows every ALIVE seconds that it is there; one that is SILENT for longer died with its process, and any instance
marks its stack *_FAILED.
ponytail: a token that expires mid-run fails the stack; move to orchestration-worker + a service token if long stacks matter.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Body, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, delete, func, select, update
from sqlalchemy.orm import Mapped, Session, mapped_column

from shared.domain import owns, visible_projects
from shared.auth_middleware import CurrentUser

from . import engine as eng
from .main import DB, Base, SessionLocal

router = APIRouter()
log = logging.getLogger("orchestration-api")
ALIVE, SILENT = 30, 150   # seconds
ID_WIDTH = 128
now = lambda: datetime.now(timezone.utc)  # noqa: E731


class Stack(Base):
    __tablename__ = "orchestration_stacks"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid.uuid4()))
    parent_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="CREATE_IN_PROGRESS")
    status_reason: Mapped[str | None] = mapped_column(String(255))
    template: Mapped[str] = mapped_column(Text, nullable=False)
    parameters: Mapped[str] = mapped_column(Text, default="{}")
    outputs: Mapped[str] = mapped_column(Text, default="{}")
    disable_rollback: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class StackResource(Base):
    __tablename__ = "orchestration_stack_resources"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid.uuid4()))
    stack_id: Mapped[str] = mapped_column(String(64), ForeignKey("orchestration_stacks.id"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    type: Mapped[str] = mapped_column(String(64), nullable=False)
    physical_id: Mapped[str | None] = mapped_column(String(ID_WIDTH))
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    status_reason: Mapped[str | None] = mapped_column(String(255))
    properties: Mapped[str] = mapped_column(Text, default="{}")
    attributes: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, onupdate=now)


class StackEvent(Base):
    __tablename__ = "orchestration_stack_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    stack_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    resource_name: Mapped[str | None] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class StackIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    template: dict | str
    parameters: dict = Field(default_factory=dict)
    disable_rollback: bool = False


class StackUpdate(BaseModel):
    template: dict | str
    parameters: dict = Field(default_factory=dict)


def _run(fn):  # tests replace this with an inline call
    threading.Thread(target=fn, daemon=True).start()


def _stack(db, user, ref) -> Stack:
    """By id, or by name: the caller's own project first, because an admin may see several of one name."""
    named = (Stack.name == ref) & Stack.parent_id.is_(None)
    found = [s for s in db.scalars(select(Stack).where((Stack.id == ref) | named)) if owns(user, s.project_id)]
    found = [s for s in found if s.id == ref] or [s for s in found if s.project_id == user.get("project_id")] or found
    if not found:
        raise HTTPException(status_code=404, detail="Stack not found")
    if len(found) > 1:
        raise HTTPException(status_code=409, detail=f"Several stacks are named {ref}; use the id")
    return found[0]


def _busy(s):
    if s.status.endswith("IN_PROGRESS"):
        raise HTTPException(status_code=409, detail=f"Stack is {s.status}")


def _claim(db, s, status) -> None:
    """Take the stack for one run; of two requests at once only one gets it."""
    if not db.execute(update(Stack).where(Stack.id == s.id, Stack.status == s.status).values(status=status, updated_at=now())).rowcount:
        db.rollback()
        raise HTTPException(status_code=409, detail="Another request is changing the stack")
    db.add(StackEvent(stack_id=s.id, status=status))
    db.commit()


def _touch(ids) -> None:
    with SessionLocal() as db:
        db.execute(update(Stack).where(Stack.id.in_(ids)).values(updated_at=now()))
        db.commit()


@contextmanager
def _alive(ids: set):
    stop = threading.Event()

    def beat():
        while not stop.wait(ALIVE):
            try:
                _touch(list(ids))
            except Exception as exc:  # best-effort: tried again in a moment
                log.warning("stack %s: %s", ids, exc)
    threading.Thread(target=beat, daemon=True).start()
    try:
        yield
    finally:
        stop.set()


def _job(sid: str, verb: str, api, work):
    """A run of `work(db, stack)`. Whatever happens in it, the stack does not stay in progress."""
    def job():
        api.running = {sid}   # with the nested stacks that it makes
        with _alive(api.running), SessionLocal() as db:
            api.db, api.parent_id = db, sid
            try:
                s = db.get(Stack, sid)
                api.project_id = s.project_id
                work(db, s)
            except Exception as exc:  # best-effort: the reason goes to the owner
                log.exception("stack %s", sid)
                db.rollback()
                if s := db.get(Stack, sid):
                    _set(db, s, f"{verb}_FAILED", str(exc) or type(exc).__name__)
    return job


def _api(request: Request) -> eng.Api:
    authorization = eng.caller_authorization(request.headers)
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization header required")
    return eng.Api(authorization)


def _parse(template, parameters):
    try:
        t = eng.load(template)
        p = eng.merge_params(t, parameters)
        eng.order(t)
        return t, p
    except eng.TemplateError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _out(s: Stack) -> dict:
    return {"id": s.id, "stack_name": s.name, "project_id": s.project_id, "stack_status": s.status,
            "stack_status_reason": s.status_reason, "parameters": json.loads(s.parameters),
            "outputs": json.loads(s.outputs), "disable_rollback": s.disable_rollback,
            "creation_time": s.created_at, "updated_time": s.updated_at}


def _pid(r: StackResource) -> str:
    return json.loads(r.attributes or "{}").get("id") or r.physical_id


def _recorder(db, stack_id):
    def record(name, rtype, status, reason=None, pid=None, props=None, attrs=None):
        r = db.scalar(select(StackResource).where(StackResource.stack_id == stack_id, StackResource.name == name))
        news = not r or r.status != status   # an id that is noted is no event
        if status == "DELETE_COMPLETE" and r:
            db.delete(r)
        else:
            r = r or StackResource(stack_id=stack_id, name=name, type=rtype, status=status)
            r.status, r.status_reason = status, reason
            if props is not None:
                r.properties = eng.dumps(props)
            if attrs is not None:
                r.attributes = eng.dumps(attrs)
            if pid:   # that of a group is all its servers: the column may show only the first ones
                r.physical_id = pid if len(pid) <= ID_WIDTH else pid[:ID_WIDTH - 3] + "..."
                r.attributes = eng.dumps({**json.loads(r.attributes or "{}"), "id": pid})
            db.add(r)
        if news:
            db.add(StackEvent(stack_id=stack_id, resource_name=name, status=status, reason=reason))
        try:
            db.commit()
        except Exception:   # the session stays usable for what the run does next
            db.rollback()
            raise
    return record


def _set(db, s, status, reason=None):
    s.status, s.status_reason = status, (reason or "")[:255] or None
    db.add(StackEvent(stack_id=s.id, status=status, reason=s.status_reason))
    db.commit()


def _state(db, stack_id):
    """What exists: (state, {name: type and properties}, leftovers). A resource whose update or deletion failed still exists;
    one that was never finished is a leftover."""
    rows = db.scalars(select(StackResource).where(StackResource.stack_id == stack_id, StackResource.physical_id.is_not(None))).all()
    half = [r for r in rows if r.status in ("CREATE_FAILED", "CREATE_IN_PROGRESS")]
    there = [r for r in rows if r not in half]
    return ({r.name: {**json.loads(r.attributes), "id": _pid(r)} for r in there},
            {r.name: {"type": r.type, "properties": json.loads(r.properties)} for r in there},
            [(r.name, r.type, _pid(r)) for r in half])


def _forget(db, stack_id) -> None:
    """The rows of a stack, in the order that the foreign key wants."""
    for q in (delete(StackResource).where(StackResource.stack_id == stack_id), delete(StackEvent).where(StackEvent.stack_id == stack_id),
              delete(Stack).where(Stack.id == stack_id)):
        db.execute(q)
    db.commit()


def _made_by(db, s) -> list[tuple]:
    """Everything that the stack made, in the order to delete it: first what its template does not name (a failed update made
    it), the newest first."""
    rows = {r.name: r for r in db.scalars(select(StackResource).where(StackResource.stack_id == s.id, StackResource.physical_id.is_not(None)))}
    born = dict(db.execute(select(StackEvent.resource_name, func.max(StackEvent.id)).where(
        StackEvent.stack_id == s.id, StackEvent.status == "CREATE_IN_PROGRESS").group_by(StackEvent.resource_name)).all())
    known = [n for n in reversed(eng.order(json.loads(s.template))) if n in rows]
    extra = sorted(set(rows) - set(known), key=lambda n: born.get(n, 0), reverse=True)
    return [(n, rows[n].type, _pid(rows[n])) for n in [*extra, *known]]


def _create(api):
    def work(db, s):
        t, p = json.loads(s.template), json.loads(s.parameters)
        err, state = eng.create(t, p, s.name, api, _recorder(db, s.id), rollback=not s.disable_rollback)
        if err:
            _set(db, s, "CREATE_FAILED" if s.disable_rollback else "ROLLBACK_FAILED" if _made_by(db, s) else "ROLLBACK_COMPLETE", err)
        else:
            s.outputs = eng.dumps(eng.outputs(t, p, state))
            _set(db, s, "CREATE_COMPLETE")
    return work


@router.post("/stacks", status_code=201)
def create_stack(user: CurrentUser, data: StackIn, request: Request, db: DB):
    api = _api(request)
    t, p = _parse(data.template, data.parameters)
    pid = user.get("project_id") or ""   # a domain token has no project: the create is refused
    if db.scalar(select(Stack).where(Stack.project_id == pid, Stack.name == data.name)):
        raise HTTPException(status_code=409, detail="Stack name already exists in this project")
    s = Stack(project_id=pid, name=data.name, template=eng.dumps(t), parameters=eng.dumps(p), disable_rollback=data.disable_rollback)
    db.add(s)
    db.flush()  # assigns s.id
    db.add(StackEvent(stack_id=s.id, status="CREATE_IN_PROGRESS"))
    db.commit()
    out = {"id": s.id, "stack_name": s.name, "stack_status": s.status}
    _run(_job(out["id"], "CREATE", api, _create(api)))
    return out


@router.post("/stacks/preview")
def preview_stack(user: CurrentUser, data: StackIn):
    t, p = _parse(data.template, data.parameters)
    return {"stack_name": data.name, "parameters": p, "resources": eng.preview(t, p)}


@router.get("/stacks")
def list_stacks(user: CurrentUser, db: DB, status: str | None = None):
    q = select(Stack).where(Stack.parent_id.is_(None)).order_by(Stack.created_at.desc())
    if (ids := visible_projects(user)) is not None:
        q = q.where(Stack.project_id.in_(ids))
    if status:
        q = q.where(Stack.status == status)
    return {"stacks": [_out(s) for s in db.scalars(q)]}


@router.get("/stacks/{ref}")
def show_stack(user: CurrentUser, ref: str, db: DB):
    return {"stack": _out(_stack(db, user, ref))}


@router.get("/stacks/{ref}/template")
def stack_template(user: CurrentUser, ref: str, db: DB):
    return json.loads(_stack(db, user, ref).template)


@router.get("/stacks/{ref}/outputs")
def stack_outputs(user: CurrentUser, ref: str, db: DB):
    return {"outputs": json.loads(_stack(db, user, ref).outputs)}


@router.get("/stacks/{ref}/resources")
def stack_resources(user: CurrentUser, ref: str, db: DB):
    s = _stack(db, user, ref)
    rows = db.scalars(select(StackResource).where(StackResource.stack_id == s.id).order_by(StackResource.updated_at)).all()
    return {"resources": [{"resource_name": r.name, "resource_type": r.type, "physical_resource_id": _pid(r),
                           "resource_status": r.status, "resource_status_reason": r.status_reason,
                           "updated_time": r.updated_at} for r in rows]}


@router.get("/stacks/{ref}/events")
def stack_events(user: CurrentUser, ref: str, db: DB):
    s = _stack(db, user, ref)
    rows = db.scalars(select(StackEvent).where(StackEvent.stack_id == s.id).order_by(StackEvent.id)).all()
    return {"events": [{"id": e.id, "resource_name": e.resource_name or s.name, "resource_status": e.status,
                        "resource_status_reason": e.reason, "event_time": e.created_at} for e in rows]}


def recover_stuck_stacks(db: Session) -> int:
    """Stacks whose run died with its process. A run of another instance is alive, and is left alone."""
    stuck = db.scalars(select(Stack).where(Stack.status.like("%_IN_PROGRESS"), Stack.updated_at < now() - timedelta(seconds=SILENT)).with_for_update(skip_locked=True)).all()
    for s in stuck:
        target = s.status.replace("_IN_PROGRESS", "_FAILED") if s.status.endswith("_IN_PROGRESS") else f"{s.status}_FAILED"
        s.status = target
        s.status_reason = "interrupted by service restart"
        db.add(StackEvent(stack_id=s.id, status=target, reason="interrupted by service restart"))
    if stuck:
        db.commit()
    return len(stuck)


def start_recovery() -> None:
    def loop():
        while True:
            try:
                with SessionLocal() as db:
                    recover_stuck_stacks(db)
            except Exception as exc:  # best-effort: tried again in a minute
                log.warning("stuck stacks were not looked for: %s", exc)
            time.sleep(60)
    threading.Thread(target=loop, daemon=True).start()


@router.put("/stacks/{ref}", status_code=202)
def update_stack(user: CurrentUser, ref: str, data: StackUpdate, request: Request, db: DB):
    api = _api(request)
    s = _stack(db, user, ref)
    _busy(s)
    if s.status.startswith("ROLLBACK") or s.status == "CREATE_FAILED":
        raise HTTPException(status_code=409, detail=f"Stack is {s.status}; delete it and create it again")
    old, (new, p) = json.loads(s.template), _parse(data.template, data.parameters)
    sid, old_p, (state, made, _) = s.id, json.loads(s.parameters), _state(db, s.id)
    try:
        eng.plan(old, old_p, new, p, s.name, state, made)
    except eng.TemplateError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _claim(db, s, "UPDATE_IN_PROGRESS")

    def work(db2, st):
        state, made, leftovers = _state(db2, sid)
        err, state = eng.update(old, old_p, new, p, st.name, api, _recorder(db2, sid), state=state, made=made, leftovers=leftovers)
        if err:
            return _set(db2, st, "UPDATE_FAILED", err)
        st.template, st.parameters, st.outputs = eng.dumps(new), eng.dumps(p), eng.dumps(eng.outputs(new, p, state))
        _set(db2, st, "UPDATE_COMPLETE")
    _run(_job(sid, "UPDATE", api, work))
    return {"id": sid, "stack_status": "UPDATE_IN_PROGRESS"}


@router.delete("/stacks/{ref}", status_code=202)
def delete_stack(user: CurrentUser, ref: str, request: Request, db: DB):
    api = _api(request)
    s = _stack(db, user, ref)
    _busy(s)
    sid = s.id
    _claim(db, s, "DELETE_IN_PROGRESS")

    def work(db2, st):
        failed = eng.destroy(_made_by(db2, st), api, _recorder(db2, sid))
        if failed:
            return _set(db2, st, "DELETE_FAILED", "; ".join(failed))
        _forget(db2, sid)
    _run(_job(sid, "DELETE", api, work))
    return {"id": sid, "stack_status": "DELETE_IN_PROGRESS"}


@router.post("/stacks/{ref}/actions", status_code=202)
def stack_action(user: CurrentUser, ref: str, request: Request, db: DB, body: Annotated[dict, Body()]):
    """{"suspend": null} or {"resume": null}: applies to the stack's servers."""
    api = _api(request)
    s = _stack(db, user, ref)
    _busy(s)
    action = next((a for a in ("suspend", "resume") if a in body), None)
    if not action:
        raise HTTPException(status_code=400, detail="action must be 'suspend' or 'resume'")
    ok = ("CREATE_COMPLETE", "UPDATE_COMPLETE", "RESUME_COMPLETE") if action == "suspend" else ("SUSPEND_COMPLETE",)
    if s.status not in ok:
        raise HTTPException(status_code=409, detail=f"cannot {action} a stack in {s.status}")
    servers = db.scalars(select(StackResource).where(StackResource.stack_id == s.id, StackResource.type == "OS::Nova::Server")).all()
    sid = s.id
    ids = [(r.name, r.physical_id) for r in servers]
    _claim(db, s, f"{action.upper()}_IN_PROGRESS")

    def work(db2, st):
        for _, vm in ids:
            api.call("compute", "POST", f"/servers/{vm}/{action}", {})
        _set(db2, st, f"{action.upper()}_COMPLETE")
    _run(_job(sid, action.upper(), api, work))
    return {"id": sid, "stack_status": f"{action.upper()}_IN_PROGRESS"}
