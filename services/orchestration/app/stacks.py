"""Heat-like stacks: /stacks CRUD, preview, resources, events, outputs, suspend/resume.

Create/update/delete answer 202 and run in a background thread of the API process, using the caller's own token.
A run shows every ALIVE seconds that it is there; one that is SILENT for longer died with its process, and another instance
goes on with it: what is complete stays, what is half made is deleted and made again. For that it gets a token of the user from
auth-api, through a trust that lives as long as the run.
"""
from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Annotated, Any

import requests
from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, delete, false, func, select, update
from sqlalchemy.orm import Mapped, Session, mapped_column

from shared.db import database_away
from shared.domain import owns, visible_projects
from shared.auth_middleware import CurrentUser
from shared.internal import internal_headers

from . import engine as eng
from . import signals
from .main import DB, Base, SessionLocal

router = APIRouter()
log = logging.getLogger("orchestration-api")
ALIVE, SILENT = 30, 150   # seconds
TRIES = 3   # instances that one run may outlive, with the first
SERVICE = {"service": "orchestration"}
AUTH_API_URL = os.getenv("AUTH_API_URL", "http://auth-api:8000").rstrip("/")
ID_WIDTH = 128
GONE = "CHECK_FAILED"   # somebody deleted the resource outside of the stack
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
    run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    run_tries: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    run_input: Mapped[str | None] = mapped_column(Text, nullable=True)   # JSON: verb, and the template and parameters of an update
    run_cancel: Mapped[bool] = mapped_column(default=False, server_default=false())
    trust_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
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


class Handle(Base):   # an address that a server calls, see signals.py
    __tablename__ = "orchestration_signal_handles"
    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid.uuid4()))
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, nullable=False)


class Signal(Base):
    __tablename__ = "orchestration_signals"
    handle_id: Mapped[str] = mapped_column(String(64), ForeignKey("orchestration_signal_handles.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), primary_key=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    data: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now, nullable=False)


class StackIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    template: dict | str
    parameters: dict = Field(default_factory=dict)
    disable_rollback: bool = False


class StackUpdate(BaseModel):
    template: dict | str
    parameters: dict = Field(default_factory=dict)
    rollback: bool = True   # an update that fails is taken back


MASK = eng.MASK   # what is shown of a hidden parameter; sent back, it means the value that it has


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


# ---- runs ----
# A run is one create, update, delete, suspend or resume. It is a thread of an instance of this service, and has a number
# (Stack.run_id). What it was asked is stored (run_input), so another instance can go on with it when this one dies.

RUNNING: set[str] = set()      # the runs of this process
STOPPING = threading.Event()   # this process is about to end: its runs stop, others take them


class Taken(BaseException):   # no handler of the engine takes it for a failure
    """This run is not ours any more: another instance has it, or this process ends. Nothing more is done or written."""


class Refused(Exception):
    """auth-api gives no token for the user any more."""


class Run:
    """What the engine works with: the API of the other services, and the state of the run."""

    def __init__(self, inner, db, stack: Stack):
        self.inner, self.db, self.parent_id, self.project_id = inner, db, stack.id, stack.project_id
        self.root, self.run_id, self.cancellable = stack.id, stack.run_id, True

    def check_mine(self) -> bool:
        """Taken when it is not; else whether a user cancelled it."""
        with SessionLocal() as db:
            row = db.execute(select(Stack.run_id, Stack.run_cancel).where(Stack.id == self.root)).first()
        if not row or row.run_id != self.run_id:
            raise Taken
        return row.run_cancel

    def go_on(self) -> None:
        """Raises when the run is to end."""
        if STOPPING.is_set():   # not in check_mine: what was done just now is still recorded
            raise Taken
        if self.check_mine() and self.cancellable:
            raise eng.ResourceFailure("cancelled by a user")

    def call(self, *a, **k):
        self.go_on()
        return self.inner.call(*a, **k)

    @contextmanager
    def part(self, halt: threading.Event):
        """For one of several resources that are worked on at the same time: a session and notes of its own. `halt` is set when
        another one failed, for what may wait long."""
        with SessionLocal() as db:
            mine = copy.copy(self)
            mine.db, mine.halt = db, halt
            yield mine


def _auth(method: str, path: str, **kw) -> dict:
    r = requests.request(method, f"{AUTH_API_URL}{path}", timeout=10, **kw)
    if r.status_code in (401, 403, 404):
        raise Refused(r.json().get("detail") if r.headers.get("content-type", "").startswith("application/json") else r.text[:100])
    r.raise_for_status()
    return r.json() if r.content else {}


def _trust(authorization: str) -> str | None:
    """So that another instance can go on in the name of the user: this one has their token only in its memory."""
    try:
        return _auth("POST", "/internal/trusts", json=SERVICE, headers={**internal_headers(), "Authorization": authorization})["id"]
    except Exception as exc:  # best-effort: the run goes on without, and ends with this process
        log.warning("no trust for the run of a stack: %s", exc)
        return None


def _renewed(trust_id: str) -> str:
    return "Bearer " + _auth("POST", f"/internal/trusts/{trust_id}/token", json=SERVICE, headers=internal_headers())["token"]


def _end_trust(trust_id: str | None) -> None:
    if trust_id:
        try:
            _auth("DELETE", f"/internal/trusts/{trust_id}", json=SERVICE, headers=internal_headers())
        except Exception as exc:  # best-effort: it ends by itself after a day
            log.warning("trust %s was not ended: %s", trust_id, exc)


def _claim(db, s, verb: str, **asked) -> str:
    """Take the stack for one run; of two requests at once only one gets it."""
    run_id = str(uuid.uuid4())
    if not db.execute(update(Stack).where(Stack.id == s.id, Stack.status == s.status).values(
            status=f"{verb}_IN_PROGRESS", updated_at=now(), run_id=run_id, run_tries=1, run_cancel=False, trust_id=None,
            run_input=eng.dumps({"verb": verb, **asked}))).rowcount:
        db.rollback()
        raise HTTPException(status_code=409, detail="Another request is changing the stack")
    db.add(StackEvent(stack_id=s.id, status=f"{verb}_IN_PROGRESS"))
    db.commit()
    return run_id


def _touch(run_id: str) -> None:
    with SessionLocal() as db:
        db.execute(update(Stack).where(Stack.run_id == run_id).values(updated_at=now()))
        db.commit()


@contextmanager
def _alive(run_id: str):
    stop = threading.Event()

    def beat():
        while not stop.wait(ALIVE):
            try:
                _touch(run_id)
            except Exception as exc:  # best-effort: tried again in a moment
                log.warning("run %s: %s", run_id, exc)
    threading.Thread(target=beat, daemon=True).start()
    RUNNING.add(run_id)
    try:
        yield
    finally:
        stop.set()
        RUNNING.discard(run_id)


def _job(sid: str, run_id: str, api=None):
    """The run `run_id` of a stack: with the caller's own `api`, or taken over from an instance that died. Whatever happens in
    it, the stack does not stay in progress."""
    def job():
        with _alive(run_id), SessionLocal() as db:
            s = db.get(Stack, sid)
            if not s or s.run_id != run_id:
                return
            verb, trust_id = json.loads(s.run_input)["verb"], s.trust_id
            try:
                if api:
                    trust_id = s.trust_id = _trust(api.headers["Authorization"]) if getattr(api, "headers", None) else None
                    db.commit()
                    inner = api
                else:
                    try:
                        inner = eng.Api(_renewed(trust_id))
                    except Refused as exc:
                        raise Refused(f"interrupted by service restart, and not continued: {exc}") from exc
                    except requests.RequestException as exc:
                        log.warning("stack %s: no token to go on with, tried again later: %s", sid, exc)
                        return
                inner.renew = lambda: _renewed(trust_id) if trust_id else inner.headers["Authorization"]
                WORK[verb](db, s, Run(inner, db, s))
            except Taken:
                db.rollback()
                log.info("stack %s: run %s stops here", sid, run_id)
                return
            except Exception as exc:  # best-effort: the reason goes to the owner
                log.exception("stack %s", sid)
                if database_away(exc):   # the run goes on where it was, when it has been silent for a while: recover_stuck_stacks
                    return
                db.rollback()
                if s := db.get(Stack, sid):
                    _done(db, s, f"{verb}_FAILED", str(exc) or type(exc).__name__)
            _end_trust(trust_id)
    return job


def stop_runs(wait: float = 10) -> None:
    """This process ends: its runs stop at their next step, and the other instances need not wait until they look dead."""
    STOPPING.set()
    mine, until = set(RUNNING), time.monotonic() + wait
    while RUNNING and time.monotonic() < until:
        time.sleep(0.2)
    if mine:
        with SessionLocal() as db:
            db.execute(update(Stack).where(Stack.run_id.in_(mine), Stack.status.like("%_IN_PROGRESS")).values(updated_at=now() - timedelta(seconds=SILENT + 1)))
            db.commit()


def _api(request: Request) -> eng.Api:
    authorization = eng.caller_authorization(request.headers)
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization header required")
    return eng.Api(authorization)


def _full(params: dict, s: Stack) -> dict:
    return eng.pseudo(params, s.name, s.id, s.project_id)


def _parse(template, parameters):
    try:
        t = eng.load(template)
        p = eng.merge_params(t, parameters)
        eng.order(t)
        eng.preview(t, eng.pseudo(p, "", "", ""))   # its conditions and functions work, and nothing refers to what they leave out
        return t, p
    except eng.TemplateError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _out(s: Stack) -> dict:
    return {"id": s.id, "stack_name": s.name, "project_id": s.project_id, "stack_status": s.status,
            "stack_status_reason": s.status_reason,
            "parameters": {k: MASK if k in eng.hidden(json.loads(s.template)) else v for k, v in json.loads(s.parameters).items()},
            "outputs": json.loads(s.outputs), "disable_rollback": s.disable_rollback,
            "creation_time": s.created_at, "updated_time": s.updated_at}


def _pid(r: StackResource) -> str:
    return json.loads(r.attributes or "{}").get("id") or r.physical_id


def _recorder(db, stack_id, run: Run | None = None):
    lock = threading.Lock()   # several resources at the same time write with one session

    def record(*a, **k):
        with lock:
            write(*a, **k)

    def write(name, rtype, status, reason=None, pid=None, props=None, attrs=None):
        if mine := getattr(run, "check_mine", None):
            mine()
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
    half = [r for r in rows if r.status in ("CREATE_FAILED", "CREATE_IN_PROGRESS", "DELETE_IN_PROGRESS", GONE)]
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


def _done(db, s, status, reason=None) -> None:
    s.run_id = s.run_input = s.trust_id = None
    _set(db, s, status, reason)


def _create(db, s, run):
    t, p, rec, asked = json.loads(s.template), _full(json.loads(s.parameters), s), _recorder(db, s.id, run), json.loads(s.run_input)
    err = asked.get("failed")   # it died while it rolled back
    if not err:
        state, _, leftovers = _state(db, s.id)
        err = "; ".join(eng.destroy(leftovers, run, rec))
        if not err:
            err, state = eng.create(t, p, s.name, run, rec, rollback=False, state=state)
    if not err:
        s.outputs = eng.dumps(eng.outputs(t, p, state))
        return _done(db, s, "CREATE_COMPLETE")
    if s.disable_rollback:
        return _done(db, s, "CREATE_FAILED", err)
    s.run_input = eng.dumps({**asked, "failed": err})
    db.commit()
    run.cancellable = False
    eng.destroy(_made_by(db, s), run, rec, eng.effective(t, p))
    _done(db, s, "ROLLBACK_FAILED" if _made_by(db, s) else "ROLLBACK_COMPLETE", err)


def _update(db, s, run):
    asked, rec = json.loads(s.run_input), _recorder(db, s.id, run)
    old, old_p, new, new_p = json.loads(s.template), json.loads(s.parameters), asked["template"], asked["parameters"]
    err = asked.get("failed")   # it died while it was taken back
    if not err:
        state, made, leftovers = _state(db, s.id)
        err, state = eng.update(old, _full(old_p, s), new, _full(new_p, s), s.name, run, rec, state=state, made=made, leftovers=leftovers)
        if not err:
            db.execute(delete(StackResource).where(StackResource.stack_id == s.id, StackResource.physical_id.is_(None), StackResource.name.not_in(new["resources"])))
            s.template, s.parameters, s.outputs = eng.dumps(new), eng.dumps(new_p), eng.dumps(eng.outputs(new, _full(new_p, s), state))
            return _done(db, s, "UPDATE_COMPLETE")
        if not asked.get("rollback"):
            return _done(db, s, "UPDATE_FAILED", err)
        s.run_input = eng.dumps({**asked, "failed": err})
        _set(db, s, "UPDATE_ROLLBACK_IN_PROGRESS", err)
    run.cancellable = False
    state, made, leftovers = _state(db, s.id)
    worse, state = eng.update(new, _full(new_p, s), old, _full(old_p, s), s.name, run, rec, state=state, made=made, leftovers=leftovers, back=True)
    if worse:
        return _done(db, s, "UPDATE_ROLLBACK_FAILED", f"{worse} (while taking back: {err})")
    db.execute(delete(StackResource).where(StackResource.stack_id == s.id, StackResource.physical_id.is_(None)))
    s.outputs = eng.dumps(eng.outputs(old, _full(old_p, s), state))
    _done(db, s, "UPDATE_ROLLBACK_COMPLETE", err)


def _delete(db, s, run):
    t = eng.effective(json.loads(s.template), _full(json.loads(s.parameters), s))
    if failed := eng.destroy(_made_by(db, s), run, _recorder(db, s.id, run), t):
        return _done(db, s, "DELETE_FAILED", "; ".join(failed))
    _forget(db, s.id)


def _power(verb: str, there: str):
    def work(db, s, run):
        for r in db.scalars(select(StackResource).where(StackResource.stack_id == s.id, StackResource.type == "OS::Nova::Server")).all():
            if (run.call("compute", "GET", f"/servers/{_pid(r)}") or {}).get("status") != there:
                run.call("compute", "POST", f"/servers/{_pid(r)}/{verb.lower()}", {})
        _done(db, s, f"{verb}_COMPLETE")
    return work


WORK = {"CREATE": _create, "UPDATE": _update, "DELETE": _delete, "SUSPEND": _power("SUSPEND", "SUSPENDED"), "RESUME": _power("RESUME", "ACTIVE")}


@router.post("/stacks", status_code=201)
def create_stack(user: CurrentUser, data: StackIn, request: Request, db: DB):
    api = _api(request)
    t, p = _parse(data.template, data.parameters)
    pid = user.get("project_id") or ""   # a domain token has no project: the create is refused
    if db.scalar(select(Stack).where(Stack.project_id == pid, Stack.name == data.name)):
        raise HTTPException(status_code=409, detail="Stack name already exists in this project")
    s = Stack(project_id=pid, name=data.name, template=eng.dumps(t), parameters=eng.dumps(p), disable_rollback=data.disable_rollback,
              run_id=str(uuid.uuid4()), run_tries=1, run_input=eng.dumps({"verb": "CREATE"}))
    db.add(s)
    db.flush()  # assigns s.id
    db.add(StackEvent(stack_id=s.id, status="CREATE_IN_PROGRESS"))
    db.commit()
    out, run_id = {"id": s.id, "stack_name": s.name, "stack_status": s.status}, s.run_id
    _run(_job(out["id"], run_id, api))
    return out


@router.post("/stacks/preview")
def preview_stack(user: CurrentUser, data: StackIn):
    t, p = _parse(data.template, data.parameters)
    return {"stack_name": data.name, "parameters": p, "resources": eng.preview(t, eng.pseudo(p, data.name, "", user.get("project_id") or ""))}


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


class SignalIn(BaseModel):
    status: str = Field(default="SUCCESS", pattern="^(SUCCESS|FAILURE)$")
    reason: str | None = None
    data: Any = None
    id: str | None = Field(default=None, min_length=1, max_length=64)


@router.post("/stack-signals/{token}")
async def signal_stack(token: str, request: Request):
    """Without a login: the address is the secret. No body means SUCCESS."""
    raw = b""
    async for piece in request.stream():
        raw += piece
        if len(raw) > 2 * signals.MAX_DATA:
            raise HTTPException(status_code=413, detail="the signal is too large")
    try:   # curl sends JSON as a form when nobody tells it the type, so the type does not count
        given = SignalIn.model_validate_json(raw.replace(b"\\u0000", b"")) if raw.strip() else SignalIn()   # PostgreSQL has no NUL in a text
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail='a signal is JSON: {"status": "SUCCESS" or "FAILURE", "reason": text, "data": anything, "id": text}') from exc
    if given.data is not None and len(eng.dumps(given.data)) > signals.MAX_DATA:
        raise HTTPException(status_code=413, detail=f"data has at most {signals.MAX_DATA} characters")
    try:
        await run_in_threadpool(signals.give, token, given.status, given.reason, given.data, given.id)
    except signals.Unknown:
        raise HTTPException(status_code=404, detail="Not found") from None
    except signals.Full:
        raise HTTPException(status_code=409, detail=f"there are {signals.MAX} signals already") from None
    return {"status": "received"}


def recover_stuck_stacks(db: Session) -> int:
    """Runs that died with their process: this instance goes on with them. A run of another instance is alive, and is left alone."""
    n = 0
    while s := db.scalar(select(Stack).where(Stack.parent_id.is_(None), Stack.status.like("%_IN_PROGRESS"), Stack.updated_at < now() - timedelta(seconds=SILENT))
                         .limit(1).with_for_update(skip_locked=True)):
        n += 1
        s.run_id = str(uuid.uuid4())
        if s.trust_id and s.run_input and s.run_tries < TRIES:
            s.run_tries, s.updated_at = s.run_tries + 1, now()
            db.add(StackEvent(stack_id=s.id, status=s.status, reason="continued after a restart of the service"))
            sid, run_id = s.id, s.run_id
            db.commit()
            log.info("stack %s: going on with a run of another instance", sid)
            _run(_job(sid, run_id))
        else:
            trust_id = s.trust_id
            _done(db, s, s.status.replace("_IN_PROGRESS", "_FAILED"), "interrupted by service restart" + (f", {TRIES} times" if s.run_tries >= TRIES else ""))
            _end_trust(trust_id)
    return n


def start_recovery() -> None:
    def loop():
        while not STOPPING.is_set():
            try:
                with SessionLocal() as db:
                    recover_stuck_stacks(db)
            except Exception as exc:  # best-effort: tried again in a moment
                log.warning("stuck stacks were not looked for: %s", exc)
            STOPPING.wait(15)
    threading.Thread(target=loop, daemon=True).start()


def _planned(db, user, ref: str, data: StackUpdate):
    """(stack, new template, new parameters, plan) of an update; 400 when it cannot be done, or would delete data unasked."""
    s = _stack(db, user, ref)
    _busy(s)
    if s.status.startswith("ROLLBACK") or s.status == "CREATE_FAILED":
        raise HTTPException(status_code=409, detail=f"Stack is {s.status}; delete it and create it again")
    old, old_p, (state, made, _) = json.loads(s.template), json.loads(s.parameters), _state(db, s.id)
    kept = {k: old_p[k] for k in eng.hidden(old) if data.parameters.get(k) == MASK and k in old_p}
    new, p = _parse(data.template, {**data.parameters, **kept})
    try:
        how, changes, _ = eng.plan(old, _full(old_p, s), new, _full(p, s), s.name, state, made)
    except eng.TemplateError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    plan = [{"resource_name": n, "resource_type": new["resources"][n]["type"], "action": h, "properties": sorted(changes.get(n, ()))} for n, h in how.items()]
    plan += [{"resource_name": n, "resource_type": m["type"], "action": "delete", "properties": []} for n, m in made.items() if n not in how]
    return s, new, p, plan


@router.post("/stacks/{ref}/preview")
def preview_update(user: CurrentUser, ref: str, data: StackUpdate, db: DB):
    """What an update would do to every resource: keep, update (in place), replace, create or delete."""
    return {"changes": _planned(db, user, ref, data)[3]}


@router.put("/stacks/{ref}", status_code=202)
def update_stack(user: CurrentUser, ref: str, data: StackUpdate, request: Request, db: DB):
    api = _api(request)
    s, new, p, _ = _planned(db, user, ref, data)
    sid = s.id
    _run(_job(sid, _claim(db, s, "UPDATE", template=new, parameters=p, rollback=data.rollback), api))
    return {"id": sid, "stack_status": "UPDATE_IN_PROGRESS"}


@router.delete("/stacks/{ref}", status_code=202)
def delete_stack(user: CurrentUser, ref: str, request: Request, db: DB):
    api = _api(request)
    s = _stack(db, user, ref)
    _busy(s)
    sid = s.id
    _run(_job(sid, _claim(db, s, "DELETE"), api))
    return {"id": sid, "stack_status": "DELETE_IN_PROGRESS"}


@router.post("/stacks/{ref}/actions", status_code=202)
def stack_action(user: CurrentUser, ref: str, request: Request, db: DB, body: Annotated[dict, Body()]):
    """{"suspend": null} or {"resume": null}: applies to the stack's servers. {"cancel": null} ends a creation or an update that
    is running: a creation is rolled back, an update stops where it is."""
    api = _api(request)
    s = _stack(db, user, ref)
    if "cancel" in body:
        if s.parent_id or not db.execute(update(Stack).where(Stack.id == s.id, Stack.status.in_(("CREATE_IN_PROGRESS", "UPDATE_IN_PROGRESS")))
                                         .values(run_cancel=True)).rowcount:
            raise HTTPException(status_code=409, detail=f"Stack is {s.status}; only a running creation or update can be cancelled")
        db.commit()
        return {"id": s.id, "stack_status": s.status}
    _busy(s)
    verb = next((a.upper() for a in ("suspend", "resume") if a in body), None)
    if not verb:
        raise HTTPException(status_code=400, detail="action must be 'suspend', 'resume' or 'cancel'")
    ok = ("CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE", "RESUME_COMPLETE") if verb == "SUSPEND" else ("SUSPEND_COMPLETE",)
    if s.status not in ok:
        raise HTTPException(status_code=409, detail=f"cannot {verb.lower()} a stack in {s.status}")
    sid = s.id
    _run(_job(sid, _claim(db, s, verb), api))
    return {"id": sid, "stack_status": f"{verb}_IN_PROGRESS"}


@router.post("/stacks/{ref}/check")
def check_stack(user: CurrentUser, ref: str, request: Request, db: DB):
    """Compare every resource with what the stack gave it. One that is gone is made again by the next update."""
    api = _api(request)
    s = _stack(db, user, ref)
    _busy(s)
    out = _check(db, s.id, api)
    db.commit()
    return {"id": s.id, "stack_name": s.name, "in_sync": all(r["drift"] == "IN_SYNC" for r in out), "resources": out}


def _check(db, stack_id: str, api) -> list[dict]:
    out = []
    for r in db.scalars(select(StackResource).where(StackResource.stack_id == stack_id, StackResource.physical_id.is_not(None)).order_by(StackResource.updated_at)).all():
        if r.type in eng.NESTED:
            bad = [c for c in _check(db, _pid(r), api) if c["drift"] != "IN_SYNC"]
            drift = "IN_SYNC" if not bad else "UNKNOWN" if all(c["drift"] == "UNKNOWN" for c in bad) else "MODIFIED"
            diff = []
            for c in bad:
                if c["drift"] == "DELETED":
                    diff.append({"property": c["resource_name"], "expected": "exists", "actual": "deleted"})
                diff += [{**d, "property": f"{c['resource_name']}.{d['property']}"} for d in c["differences"]]
        else:
            drift, diff = eng.look(api, r.type, _pid(r), json.loads(r.properties), json.loads(r.attributes or "{}"))
        if drift == "DELETED" and r.status != GONE:
            r.status, r.status_reason = GONE, "deleted outside of the stack"
            db.add(StackEvent(stack_id=stack_id, resource_name=r.name, status=GONE, reason=r.status_reason))
        out.append({"resource_name": r.name, "resource_type": r.type, "physical_resource_id": _pid(r), "drift": drift, "differences": diff})
    return out
