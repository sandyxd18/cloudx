from __future__ import annotations
from shared.domain import owns, visible_projects
from shared.db import get_db_url, make_engine
from shared.config import load_service_config
load_service_config("orchestration-api")

"""
cloudx Orchestration API — Auto-Scaling Group Engine
======================================================

Independent microservice (Phase 6.2) that manages Auto-Scaling Groups:
  • Scaling Group definition (min/max instances, target CPU, cooldown)
  • The template that its servers are made from, with versions
  • The number of servers that is wanted; scaling.py makes or deletes them

Database: cloudx_orchestration
"""


import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Annotated, Literal

import requests
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy import (
    JSON, Boolean, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint, false, func, select
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker

from shared import policy
from shared.auth_middleware import AdminOrInternal, require_user_or_internal
from shared.domain import check_domain_caps, lock_domain
from shared.internal import internal_headers
from shared.schema import require_schema

from shared.refs import path_ref
from shared.request_id_middleware import RequestIDMiddleware
from shared.catalog_http import install_catalog_error_handler
from shared.cors import cors_origins

log = logging.getLogger("orchestration-api")

AUTH_API_URL = os.getenv("AUTH_API_URL", "http://auth-api:8000").rstrip("/")
DATABASE_URL = get_db_url("cloudx_orchestration", "ORCHESTRATION_DATABASE_URL")

engine = make_engine(DATABASE_URL)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


class ScalingGroup(Base):
    __tablename__ = "orchestration_scaling_groups"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid.uuid4()))
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    min_instances: Mapped[int] = mapped_column(Integer, default=1)
    max_instances: Mapped[int] = mapped_column(Integer, default=10)
    target_cpu_percent: Mapped[int | None] = mapped_column(Integer, nullable=True)   # None: only alarms and users scale it
    cooldown_seconds: Mapped[int] = mapped_column(Integer, default=300)
    scale_in_cooldown_seconds: Mapped[int] = mapped_column(Integer, default=600)
    launch_template_id: Mapped[str] = mapped_column(String(64), nullable=False)
    image_id: Mapped[str] = mapped_column(String(64), nullable=False)
    flavor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    network_id: Mapped[str] = mapped_column(String(64), nullable=False)
    load_balancer_pool_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    subnet_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(16), default="active")
    last_scale_out_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_scale_in_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # image_id, flavor_id and network_id above are those of this version
    template_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    zones: Mapped[list | None] = mapped_column(JSON, nullable=True)
    load_balancer_port: Mapped[int | None] = mapped_column(Integer, nullable=True)   # None: that of the pool
    drain_seconds: Mapped[int] = mapped_column(Integer, default=30, server_default="30")
    desired_instances: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    replace_broken: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())   # on for new groups; a new server has none of the old one's data
    health_check: Mapped[str] = mapped_column(String(16), default="server", server_default="server")   # or load-balancer: that of its pool too
    grace_seconds: Mapped[int] = mapped_column(Integer, default=300, server_default="300")   # that a new server has to get ready
    refresh: Mapped[dict | None] = mapped_column(JSON, nullable=True)   # the newest one, see health.py
    scale_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)   # why it has not the number that is wanted yet
    scale_cpu: Mapped[float | None] = mapped_column(Float, nullable=True)
    problem: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tries: Mapped[int] = mapped_column(Integer, default=0, server_default="0")   # of a server that could not be made
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    held_by: Mapped[str | None] = mapped_column(String(36), nullable=True)   # who makes and deletes its servers now, see scaling.py
    held_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )

    instances: Mapped[list["ScalingGroupInstance"]] = relationship("ScalingGroupInstance", back_populates="group", cascade="all, delete-orphan")
    templates: Mapped[list["GroupTemplate"]] = relationship("GroupTemplate", cascade="all, delete-orphan", order_by="GroupTemplate.version.desc()")
    schedules: Mapped[list["GroupSchedule"]] = relationship("GroupSchedule", cascade="all, delete-orphan", order_by="GroupSchedule.created_at")
    webhooks: Mapped[list["GroupWebhook"]] = relationship("GroupWebhook", cascade="all, delete-orphan", order_by="GroupWebhook.created_at")

    @property
    def server_count(self) -> int:
        return len(scaling.staying(self))

    @property
    def active_count(self) -> int:
        return sum(m.status == "active" for m in self.instances)

    @property
    def outdated_count(self) -> int:
        return sum(m.template_version != self.template_version for m in scaling.staying(self))


class GroupTemplate(Base):
    """What the servers of a group are made from. A change is a new version; the servers that are there keep theirs."""
    __tablename__ = "orchestration_group_templates"
    __table_args__ = (UniqueConstraint("group_id", "version", name="uq_orchestration_group_templates_version"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid.uuid4()))
    group_id: Mapped[str] = mapped_column(String(64), ForeignKey("orchestration_scaling_groups.id"), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    image_id: Mapped[str] = mapped_column(String(64), nullable=False)
    flavor_id: Mapped[str] = mapped_column(String(64), nullable=False)
    network_id: Mapped[str] = mapped_column(String(64), nullable=False)
    extra_network_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    security_group_ids: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    key_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    public_key: Mapped[str | None] = mapped_column(Text, nullable=True)   # a key pair belongs to one user, who may go
    user_data: Mapped[str | None] = mapped_column(Text, nullable=True)
    volume_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    volume_type: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class ScalingGroupInstance(Base):
    __tablename__ = "orchestration_scaling_group_instances"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid.uuid4()))
    group_id: Mapped[str] = mapped_column(String(64), ForeignKey("orchestration_scaling_groups.id"), nullable=False, index=True)
    server_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    server_name: Mapped[str] = mapped_column(String(128), nullable=False)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    port_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="active")   # see scaling.py
    template_version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    zone: Mapped[str | None] = mapped_column(String(255), nullable=True)
    leaves_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)   # draining until then
    leave_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    leave_cpu: Mapped[float | None] = mapped_column(Float, nullable=True)
    leave_action: Mapped[str | None] = mapped_column(String(16), nullable=True)   # for the history
    detached: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())   # it leaves the group and is not deleted
    protected: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())   # the group never deletes it
    replacement: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())   # nobody asked for one more
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)   # since when it is known to work
    broken_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    problem: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

    group: Mapped["ScalingGroup"] = relationship("ScalingGroup", back_populates="instances")

    @property
    def ready(self) -> bool:
        return self.ready_at is not None and self.broken_since is None


class GroupSchedule(Base):
    __tablename__ = "orchestration_group_schedules"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid.uuid4()))
    group_id: Mapped[str] = mapped_column(String(64), ForeignKey("orchestration_scaling_groups.id", ondelete="CASCADE"), nullable=False, index=True)
    cron: Mapped[str] = mapped_column(String(255), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    min_instances: Mapped[int | None] = mapped_column(Integer, nullable=True)   # None: it stays as it is
    max_instances: Mapped[int | None] = mapped_column(Integer, nullable=True)
    desired_instances: Mapped[int | None] = mapped_column(Integer, nullable=True)
    next_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    problem: Mapped[str | None] = mapped_column(String(255), nullable=True)   # why it did nothing the last time
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class GroupWebhook(Base):
    __tablename__ = "orchestration_group_webhooks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True, default=lambda: str(uuid.uuid4()))
    group_id: Mapped[str] = mapped_column(String(64), ForeignKey("orchestration_scaling_groups.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)   # the token itself is shown once
    change: Mapped[str] = mapped_column(String(8), nullable=False)   # add, remove
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    unit: Mapped[str] = mapped_column(String(8), nullable=False)   # servers, percent
    window_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)   # when the minute began whose calls are counted
    window_calls: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_called_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_result: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


class ScalingHistory(Base):
    __tablename__ = "orchestration_scaling_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(16), nullable=False)  # scale_out, scale_in, lost
    reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    server_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    avg_cpu_before: Mapped[float | None] = mapped_column(nullable=True)
    instance_count_before: Mapped[int | None] = mapped_column(Integer, nullable=True)
    instance_count_after: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


DB = Annotated[Session, Depends(get_db)]
Caller = lambda action: Annotated[dict, Depends(policy.require(f"scaling-group:{action}"))]   # noqa: E731
CallerOrWorker = lambda action: Annotated[dict, Depends(policy.require(f"scaling-group:{action}", require_user_or_internal))]   # noqa: E731


def init_db():
    require_schema(engine, "orchestration")


app = FastAPI(
    title="CloudX Orchestration API",
    description="Auto-Scaling Group Engine for CloudX",
    version="6.2.0",
)
install_catalog_error_handler(app)

if RequestIDMiddleware:
    app.add_middleware(RequestIDMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def on_startup():
    init_db()
    stacks.start_recovery()
    log.info("Orchestration API started")


@app.on_event("shutdown")
def on_shutdown():
    stacks.stop_runs()


# ── Pydantic models ───────────────────────────────────────────────────────────

GroupName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f]+$")]
Pause = Annotated[int, Field(ge=0, le=7 * 86400)]
MAX_SERVERS = 1000
Grace = Annotated[int, Field(ge=10, le=86400)]
HealthCheck = Literal["server", "load-balancer"]
Ref = Annotated[str, StringConstraints(min_length=1, max_length=255)]


class TemplateFields(BaseModel):
    """What the servers of a group are made from, besides image, flavor and network."""
    extra_network_ids: list[Ref] = Field(default_factory=list, max_length=8)
    security_groups: list[Ref] = Field(default_factory=list, max_length=20)
    key_name: Ref | None = None
    user_data: str | None = Field(None, max_length=65535)
    volume_size: int | None = Field(None, ge=1, le=65536)
    volume_type: Ref | None = None


class ScalingGroupIn(TemplateFields):
    name: GroupName
    description: str | None = Field(None, max_length=255)
    min_instances: int = Field(1, ge=0)
    max_instances: int = Field(10, ge=1, le=MAX_SERVERS)
    desired_instances: int | None = Field(None, ge=0)   # none: the minimum
    target_cpu_percent: int | None = Field(70, ge=1, le=100)   # null: no CPU target
    cooldown_seconds: Pause = 300
    scale_in_cooldown_seconds: Pause = 600
    launch_template_id: Literal["default"] = "default"   # there are no others
    image_id: str
    flavor_id: str
    network_id: str
    subnet_id: None = None   # a server is put on a network, compute chooses the subnet
    load_balancer_pool_id: str | None = None
    load_balancer_port: int | None = Field(None, ge=1, le=65535)
    drain_seconds: int = Field(30, ge=0, le=3600)
    zones: list[Ref] = Field(default_factory=list, max_length=20)
    replace_broken: bool = True
    health_check: HealthCheck = "server"
    grace_seconds: Grace = 300

    @model_validator(mode="after")
    def _limits(self):
        if self.min_instances > self.max_instances:
            raise ValueError("min_instances is more than max_instances")
        if self.desired_instances is not None and not self.min_instances <= self.desired_instances <= self.max_instances:
            raise ValueError("desired_instances is not between min_instances and max_instances")
        if self.load_balancer_port and not self.load_balancer_pool_id:
            raise ValueError("load_balancer_port is for a group with a load_balancer_pool_id")
        if self.health_check == "load-balancer" and not self.load_balancer_pool_id:
            raise ValueError("health_check load-balancer is for a group with a load_balancer_pool_id")
        return self


class ScalingGroupUpdate(TemplateFields):
    image_id: Ref | None = None
    flavor_id: Ref | None = None
    network_id: Ref | None = None
    drain_seconds: int | None = Field(None, ge=0, le=3600)
    zones: list[Ref] | None = Field(None, max_length=20)
    name: GroupName | None = None
    description: str | None = Field(None, max_length=255)
    min_instances: int | None = Field(None, ge=0)
    max_instances: int | None = Field(None, ge=1, le=MAX_SERVERS)
    target_cpu_percent: int | None = Field(None, ge=1, le=100)
    cooldown_seconds: Pause | None = None
    scale_in_cooldown_seconds: Pause | None = None
    replace_broken: bool | None = None
    health_check: HealthCheck | None = None
    grace_seconds: Grace | None = None


class ScalingGroupInstanceOut(BaseModel):
    id: str
    group_id: str
    server_id: str
    server_name: str
    ip_address: str | None
    port_id: str | None
    status: str
    zone: str | None
    template_version: int   # 0: it was brought in
    ready: bool   # it is known to work
    ready_at: datetime | None
    protected: bool
    problem: str | None   # why it is `error`
    broken_since: datetime | None
    created_at: datetime

    class Config:
        from_attributes = True


class RefreshOut(BaseModel):
    status: Literal["running", "done", "failed", "cancelled"]
    at_once: int
    started_at: datetime
    finished_at: datetime | None
    message: str | None


class ScalingGroupOut(BaseModel):
    id: str
    project_id: str
    name: str
    description: str | None
    min_instances: int
    max_instances: int
    desired_instances: int
    server_count: int   # without those that are leaving
    active_count: int   # those that do their work
    problem: str | None   # why the group is not as it should be
    retry_at: datetime | None
    target_cpu_percent: int | None
    cooldown_seconds: int
    scale_in_cooldown_seconds: int
    last_scale_out_at: datetime | None
    last_scale_in_at: datetime | None
    launch_template_id: str
    template_version: int
    image_id: str
    flavor_id: str
    network_id: str
    subnet_id: str | None
    load_balancer_pool_id: str | None
    load_balancer_port: int | None
    drain_seconds: int
    zones: list[str] | None
    replace_broken: bool
    health_check: str
    grace_seconds: int
    outdated_count: int   # servers that were not made from the newest template
    refresh: RefreshOut | None   # the newest one
    is_active: bool
    status: str
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class TemplateOut(BaseModel):
    version: int
    image_id: str
    flavor_id: str
    network_id: str
    extra_network_ids: list[str]
    security_group_ids: list[str]
    key_name: str | None
    user_data: str | None
    volume_size: int | None
    volume_type: str | None
    created_at: datetime

    class Config:
        from_attributes = True


class ScalingHistoryOut(BaseModel):
    id: int
    group_id: str
    action: str
    reason: str | None
    server_id: str | None
    avg_cpu_before: float | None
    instance_count_before: int | None
    instance_count_after: int | None
    created_at: datetime

    class Config:
        from_attributes = True


# ── Endpoints ─────────────────────────────────────────────────────────────────

def _headers(request: Request) -> dict:
    from .engine import caller_authorization
    authorization = caller_authorization(request.headers)
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization header required")
    return {"Authorization": authorization}


def _scaled(change, *args, **kw):
    try:
        return change(*args, **kw)
    except scaling.Refused as exc:
        raise HTTPException(status_code=400 if exc.limit else 409, detail=str(exc)) from exc
    except scaling.Unknown as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except scaling.Failed as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


REFS = {"image_id": ("image", "/images/", "image"), "flavor_id": ("compute", "/flavors/", "flavor"), "network_id": ("network", "/networks/", "network"),
        "extra_network_ids": ("network", "/networks/", "network"), "security_groups": ("network", "/security-groups/", "security group"),
        "key_name": ("compute", "/keypairs/", "key pair"), "volume_type": ("volume", "/volume-types/", "volume type"),
        "load_balancer_pool_id": ("load-balancer", "/pools/", "pool")}
TEMPLATE = ("image_id", "flavor_id", "network_id", *TemplateFields.model_fields)


def _things(request: Request, given: dict) -> dict:
    """`given` with ids, looked up as the caller, who may give names and whose key pairs only they see. The rest is as it was."""
    headers, out = _headers(request), dict(given)

    def look(field: str, ref: str) -> dict:
        service, path, what = REFS[field]
        thing = _scaled(scaling.ask, headers, "GET", service, path + path_ref(ref))
        if not thing:
            raise HTTPException(status_code=400, detail=f"{what} '{ref}' not found")
        return thing
    for field in REFS:
        refs = given.get(field)
        if not refs:
            continue
        if isinstance(refs, list):
            out[field] = list(dict.fromkeys(look(field, ref).get("id") or ref for ref in refs))
        elif field == "key_name":
            key = look(field, refs)
            out["key_name"], out["public_key"] = key.get("name") or refs, key["public_key"]
        elif field == "volume_type":
            out[field] = look(field, refs).get("name") or refs
        else:
            out[field] = look(field, refs).get("id") or refs
    if zones := given.get("zones"):
        info = _scaled(scaling.ask, headers, "GET", "compute", "/os-availability-zone") or {}
        there = {z["zoneName"] for z in info.get("availabilityZoneInfo", [])}
        for zone in zones:
            if zone not in there:
                raise HTTPException(status_code=400, detail=f"availability zone '{zone}' not found")
        out["zones"] = list(dict.fromkeys(zones))
    return out


def _of_template(given: dict) -> dict:
    """The columns of a template version among the fields of a request."""
    out = {k: v for k, v in given.items() if k in (*TEMPLATE, "public_key") and k != "security_groups"}
    if "security_groups" in given:
        out["security_group_ids"] = given["security_groups"]
    if "key_name" in given:
        out["public_key"] = given.get("public_key")
    return out


def _limits(project_id: str) -> dict | None:
    try:
        r = requests.get(f"{AUTH_API_URL}/internal/projects/{project_id}/quota", headers=internal_headers(), timeout=5)
        r.raise_for_status()
        return r.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("quota check skipped (auth-api): %s", exc)   # fails open like the other services
        return None


def _check_quota(db: Session, project_id: str) -> None:
    """413 when the project, or its domain, has all its groups. Nobody else makes one in the project until the commit."""
    limits = _limits(project_id) or {}

    def used(ids: list[str]) -> int:
        return db.scalar(select(func.count()).select_from(ScalingGroup).where(ScalingGroup.project_id.in_(ids)))
    lock_domain(db, f"scaling-groups:{project_id}")
    check_domain_caps(db, limits.get("domain"), {"max_scaling_groups": (used, 1)})
    if (cap := limits.get("max_scaling_groups")) is not None and used([project_id]) >= cap:
        raise HTTPException(status_code=413, detail=f"Quota exceeded: max_scaling_groups is {cap}")


def _own_group(db, user, ref: str) -> ScalingGroup:
    """By its id, or by its name in the project of the caller."""
    group = db.get(ScalingGroup, ref)
    if group is None and (project := user.get("project_id")):
        named = db.scalars(select(ScalingGroup).where(ScalingGroup.name == ref, ScalingGroup.project_id == project).limit(2)).all()
        if len(named) > 1:
            raise HTTPException(status_code=409, detail=f"Several scaling groups are called '{ref}'; use the id")
        group = named[0] if named else None
    if not group or (not owns(user, group.project_id)):
        raise HTTPException(status_code=404, detail="Scaling group not found")
    return group


@app.post("/scaling-groups", response_model=ScalingGroupOut, status_code=status.HTTP_201_CREATED)
@app.post("/orchestration/scaling-groups", response_model=ScalingGroupOut, status_code=status.HTTP_201_CREATED)
def create_scaling_group(user: Caller("group:create"), data: ScalingGroupIn, db: DB, request: Request):
    pid = user.get("project_id") or ""   # a domain token has no project: the create is refused
    given = _things(request, data.model_dump())
    _check_quota(db, pid)
    if db.scalar(select(ScalingGroup.id).where(ScalingGroup.name == data.name, ScalingGroup.project_id == pid).limit(1)):
        raise HTTPException(status_code=409, detail=f"Scaling group '{data.name}' already exists")
    first = data.min_instances if data.desired_instances is None else data.desired_instances
    group = ScalingGroup(project_id=pid, **{k: v for k, v in given.items() if k in ScalingGroup.__table__.columns and k != "desired_instances"},
                         desired_instances=first, scale_reason=f"The group was made with {first} server{'' if first == 1 else 's'}")
    group.templates.append(GroupTemplate(version=1, **_of_template(given)))
    db.add(group)
    db.commit()
    told, made = scaling.event(group, user), group.id
    db.rollback()
    scaling.publish_event("scaling_group.create", told)
    if first:
        scaling.follow(made)
    return db.get(ScalingGroup, made, populate_existing=True)


@app.get("/scaling-groups", response_model=list[ScalingGroupOut])
@app.get("/orchestration/scaling-groups", response_model=list[ScalingGroupOut])
def list_scaling_groups(user: CallerOrWorker("group:list"), db: DB, project_id: str | None = None, active_only: bool = False):
    q = select(ScalingGroup).order_by(ScalingGroup.created_at)
    ids = visible_projects(user)
    if ids is not None or project_id:  # admin (the worker) sees all projects unless it filters
        want = [project_id] if project_id and (ids is None or project_id in ids) else (ids or [user.get("project_id") or ""])
        q = q.where(ScalingGroup.project_id.in_(want))
    if active_only:
        q = q.where(ScalingGroup.is_active.is_(True))
    return db.execute(q).scalars().all()


@app.get("/scaling-groups/{group_id}", response_model=ScalingGroupOut)
@app.get("/orchestration/scaling-groups/{group_id}", response_model=ScalingGroupOut)
def get_scaling_group(user: CallerOrWorker("group:show"), group_id: str, db: DB):
    return _own_group(db, user, group_id)


@app.patch("/scaling-groups/{group_id}", response_model=ScalingGroupOut)
@app.patch("/orchestration/scaling-groups/{group_id}", response_model=ScalingGroupOut)
def update_scaling_group(user: Caller("group:update"), group_id: str, data: ScalingGroupUpdate, db: DB, request: Request):
    """What the servers are made from becomes a new version of the template; the servers that are there stay as they are."""
    ref = _own_group(db, user, group_id).id
    db.rollback()
    empty = {"target_cpu_percent", "description", "key_name", "user_data", "volume_size", "volume_type"}   # what may be taken away
    given = {k: v for k, v in data.model_dump(exclude_unset=True).items() if v is not None or k in empty}
    if any(k in REFS or k == "zones" for k in given):
        given = _things(request, given)
    group = scaling._locked(db, ref)
    if not group:
        raise HTTPException(status_code=404, detail="Scaling group not found")
    if group.status == "deleting":
        raise HTTPException(status_code=409, detail="The scaling group is being deleted")
    if given.get("name", group.name) != group.name and db.scalar(select(ScalingGroup.id).where(ScalingGroup.name == given["name"], ScalingGroup.project_id == group.project_id).limit(1)):
        raise HTTPException(status_code=409, detail=f"Scaling group '{given['name']}' already exists")
    if given.get("health_check") == "load-balancer" and not group.load_balancer_pool_id:
        raise HTTPException(status_code=400, detail="health_check load-balancer is for a group with a pool")
    changed = _new_version(group, _of_template(given))
    for field, val in given.items():
        if field in ScalingGroup.__table__.columns and getattr(group, field) != val:
            setattr(group, field, val)
            changed.append(field)
    if group.min_instances > group.max_instances:
        raise HTTPException(status_code=400, detail="min_instances is more than max_instances")
    if group.desired_instances < group.min_instances:
        scaling.want(group, group.min_instances, f"The minimum is {group.min_instances} now")
    elif group.desired_instances > group.max_instances:
        scaling.want(group, group.max_instances, f"The maximum is {group.max_instances} now")
    if changed:
        group.updated_at, group.tries, group.retry_at = datetime.now(timezone.utc), 0, None   # what failed may work now
    told = scaling.event(group, user, change=", ".join(sorted(set(changed)))) if changed else None
    db.commit()
    if told:
        scaling.publish_event("scaling_group.update", told)
        scaling.follow(ref)
    return _own_group(db, user, ref)


def _new_version(group: ScalingGroup, given: dict) -> list[str]:
    """The fields that differ from the template of the group; if there are some, it has a new version from now on."""
    now = next(t for t in group.templates if t.version == group.template_version)
    changed = [k for k, v in given.items() if getattr(now, k) != v]
    if not changed:
        return []
    keep = {c.key: getattr(now, c.key) for c in GroupTemplate.__table__.columns if c.key not in ("id", "created_at", "version")}
    group.template_version += 1
    group.templates.append(GroupTemplate(**{**keep, **given, "version": group.template_version}))
    used = {m.template_version for m in group.instances}
    for old in group.templates[:-1]:
        if old.version not in used and old.version <= group.template_version - scaling.VERSIONS:
            group.templates.remove(old)
    return [k for k in changed if k != "public_key"] or ["key_name"]


@app.delete("/scaling-groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
@app.delete("/orchestration/scaling-groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_scaling_group(user: Caller("group:delete"), group_id: str, db: DB, keep_servers: bool = False):
    """Its servers go with it, unless they are kept. What cannot go now is deleted by the upkeep; until then the group is `deleting`."""
    ref = _own_group(db, user, group_id).id
    db.rollback()
    _scaled(scaling.delete_group, ref, keep_servers, user)


class ScaleTo(BaseModel):
    desired_instances: int = Field(ge=0, le=MAX_SERVERS)


def _scale(db, user, group_id: str, reason: str, **how) -> ScalingGroup:
    ref = _own_group(db, user, group_id).id
    db.rollback()
    _scaled(scaling.change, ref, reason, user=user, **how)
    return _own_group(db, user, ref)


@app.post("/scaling-groups/{group_id}/scale", response_model=ScalingGroupOut)
@app.post("/orchestration/scaling-groups/{group_id}/scale", response_model=ScalingGroupOut)
def scale_group(user: Caller("group:scale"), group_id: str, data: ScaleTo, db: DB):
    """The number of servers that the group shall have. They are made or deleted after the answer; `problem` says when that does not work."""
    return _scale(db, user, group_id, f"Manual scaling to {data.desired_instances} requested", to=data.desired_instances)


@app.post("/scaling-groups/{group_id}/scale-out", response_model=ScalingGroupOut)
@app.post("/orchestration/scaling-groups/{group_id}/scale-out", response_model=ScalingGroupOut)
def manual_scale_out(user: Caller("group:scale"), group_id: str, db: DB):
    return _scale(db, user, group_id, "Manual scale-out requested", by=1)


@app.post("/scaling-groups/{group_id}/scale-in", response_model=ScalingGroupOut)
@app.post("/orchestration/scaling-groups/{group_id}/scale-in", response_model=ScalingGroupOut)
def manual_scale_in(user: Caller("group:scale"), group_id: str, db: DB):
    return _scale(db, user, group_id, "Manual scale-in requested", by=-1)


@app.get("/scaling-groups/{group_id}/templates", response_model=list[TemplateOut])
@app.get("/orchestration/scaling-groups/{group_id}/templates", response_model=list[TemplateOut])
def list_group_templates(user: Caller("template:list"), group_id: str, db: DB):
    """The newest version first, which new servers are made from."""
    return _own_group(db, user, group_id).templates


@app.get("/scaling-groups/{group_id}/instances", response_model=list[ScalingGroupInstanceOut])
@app.get("/orchestration/scaling-groups/{group_id}/instances", response_model=list[ScalingGroupInstanceOut])
def list_group_instances(user: CallerOrWorker("server:list"), group_id: str, db: DB):
    return sorted(_own_group(db, user, group_id).instances, key=lambda m: m.created_at)


class ProtectIn(BaseModel):
    protected: bool


@app.put("/scaling-groups/{group_id}/instances/{server}", response_model=ScalingGroupInstanceOut)
@app.put("/orchestration/scaling-groups/{group_id}/instances/{server}", response_model=ScalingGroupInstanceOut)
def protect_server(user: Caller("server:protect"), group_id: str, server: str, data: ProtectIn, db: DB):
    """The group never deletes a protected server: not to get smaller, not in a refresh, and not when it is broken."""
    ref = _own_group(db, user, group_id).id
    db.rollback()
    return _scaled(scaling.protect, ref, server, data.protected)


class AttachIn(BaseModel):
    server: Ref
    protected: bool = True   # it was not made for the group, so the group does not delete it unasked


@app.post("/scaling-groups/{group_id}/attach", response_model=ScalingGroupOut)
@app.post("/orchestration/scaling-groups/{group_id}/attach", response_model=ScalingGroupOut)
def attach_server(user: Caller("server:attach"), group_id: str, data: AttachIn, db: DB, request: Request):
    """Bring in a server that is there already; the group has one more from then on."""
    group = _own_group(db, user, group_id)
    ref, project = group.id, group.project_id
    db.rollback()
    server = _scaled(scaling.ask, _headers(request), "GET", "compute", f"/servers/{path_ref(data.server)}")
    if not server or server.get("project_id") != project:
        raise HTTPException(status_code=400, detail=f"server '{data.server}' not found in the project of the group")
    if server["status"] != "ACTIVE":
        raise HTTPException(status_code=409, detail=f"The server has to be ACTIVE; it is {server['status']}")
    _scaled(scaling.attach, ref, server, data.protected, user)
    return _own_group(db, user, ref)


class DetachIn(BaseModel):
    server: Ref
    replace: bool = False


@app.post("/scaling-groups/{group_id}/detach", response_model=ScalingGroupOut)
@app.post("/orchestration/scaling-groups/{group_id}/detach", response_model=ScalingGroupOut)
def detach_server(user: Caller("server:detach"), group_id: str, data: DetachIn, db: DB):
    """Take a server out of the group and its pool. It is not deleted; the group has one less, or makes another one with `replace`."""
    ref = _own_group(db, user, group_id).id
    db.rollback()
    _scaled(scaling.detach, ref, data.server, data.replace, user)
    return _own_group(db, user, ref)


class RefreshIn(BaseModel):
    at_once: int | None = Field(None, ge=1, le=MAX_SERVERS)   # none: a tenth of the group


@app.post("/scaling-groups/{group_id}/refresh", response_model=ScalingGroupOut)
@app.post("/orchestration/scaling-groups/{group_id}/refresh", response_model=ScalingGroupOut)
def refresh_group(user: Caller("group:refresh"), group_id: str, data: RefreshIn, db: DB):
    """Renew the servers that were not made from the newest template, some at a time; `refresh` in the group says how far it is."""
    ref = _own_group(db, user, group_id).id
    db.rollback()
    _scaled(scaling.refresh, ref, data.at_once, user)
    return _own_group(db, user, ref)


@app.delete("/scaling-groups/{group_id}/refresh", response_model=ScalingGroupOut)
@app.delete("/orchestration/scaling-groups/{group_id}/refresh", response_model=ScalingGroupOut)
def cancel_refresh(user: Caller("group:refresh"), group_id: str, db: DB):
    ref = _own_group(db, user, group_id).id
    db.rollback()
    _scaled(scaling.cancel_refresh, ref, user)
    return _own_group(db, user, ref)


@app.get("/scaling-groups/{group_id}/history", response_model=list[ScalingHistoryOut])
@app.get("/orchestration/scaling-groups/{group_id}/history", response_model=list[ScalingHistoryOut])
def get_scaling_history(user: Caller("history:list"), group_id: str, db: DB, limit: Annotated[int, Query(ge=1, le=1000)] = 200):
    """The newest first."""
    ref = _own_group(db, user, group_id).id
    return db.scalars(select(ScalingHistory).where(ScalingHistory.group_id == ref).order_by(ScalingHistory.id.desc()).limit(limit)).all()


class StepFields(BaseModel):
    amount: int = Field(1, ge=1, le=MAX_SERVERS)
    unit: Literal["servers", "percent"] = "servers"   # percent of the servers that the group has, at least one

    @model_validator(mode="after")
    def _sense(self):
        if self.unit == "percent" and self.amount > 100 and "remove" in (getattr(self, "change", ""), {"scale_in": "remove"}.get(getattr(self, "action", ""))):
            raise ValueError("no more than 100 percent can be removed")
        return self


def _child(db, user, group_id: str, kind, ref: str):
    """A schedule or webhook of a group of the caller."""
    group = _own_group(db, user, group_id)
    found = db.get(kind, ref)
    if not found or found.group_id != group.id:
        raise HTTPException(status_code=404, detail="Not found")
    return found


def _add_child(db, user, group_id: str, kind, limit: int, what: str, **values):
    ref = _own_group(db, user, group_id).id
    db.rollback()
    group = scaling._locked(db, ref)
    if not group or group.status == "deleting":
        raise HTTPException(status_code=409, detail="The scaling group is being deleted")
    if db.scalar(select(func.count()).select_from(kind).where(kind.group_id == ref)) >= limit:
        raise HTTPException(status_code=409, detail=f"A scaling group has at most {limit} {what}")
    db.add(made := kind(group_id=ref, **values))
    told = scaling.event(group, user, change=what)
    db.commit()
    scaling.publish_event("scaling_group.update", told)
    return made


def _drop_child(db, user, group_id: str, kind, ref: str, what: str) -> None:
    found = _child(db, user, group_id, kind, ref)
    told = scaling.event(db.get(ScalingGroup, found.group_id), user, change=what)
    db.delete(found)
    db.commit()
    scaling.publish_event("scaling_group.update", told)


class ScheduleIn(BaseModel):
    cron: str = Field(max_length=255, description="Minute, hour, day of the month, month, day of the week")
    timezone: str = Field("UTC", max_length=64)
    min_instances: int | None = Field(None, ge=0, le=MAX_SERVERS)
    max_instances: int | None = Field(None, ge=1, le=MAX_SERVERS)
    desired_instances: int | None = Field(None, ge=0, le=MAX_SERVERS)

    @model_validator(mode="after")
    def _sense(self):
        low, high, number = self.min_instances, self.max_instances, self.desired_instances
        if (low, high, number) == (None, None, None):
            raise ValueError("a schedule changes min_instances, max_instances or desired_instances")
        if low is not None and high is not None and low > high:
            raise ValueError("min_instances is more than max_instances")
        if number is not None and not (low or 0) <= number <= (MAX_SERVERS if high is None else high):
            raise ValueError("desired_instances is not between min_instances and max_instances")
        self.cron = " ".join(self.cron.split())
        if not schedules.following(self.cron, self.timezone, datetime.now(timezone.utc)):
            raise ValueError(f"cron: {self.cron!r} never comes")
        return self


class ScheduleOut(BaseModel):
    id: str
    group_id: str
    cron: str
    timezone: str
    min_instances: int | None
    max_instances: int | None
    desired_instances: int | None
    next_at: datetime | None
    last_at: datetime | None
    problem: str | None   # why it did nothing the last time
    created_at: datetime

    class Config:
        from_attributes = True


@app.get("/scaling-groups/{group_id}/schedules", response_model=list[ScheduleOut])
@app.get("/orchestration/scaling-groups/{group_id}/schedules", response_model=list[ScheduleOut])
def list_group_schedules(user: Caller("schedule:list"), group_id: str, db: DB):
    return _own_group(db, user, group_id).schedules


@app.post("/scaling-groups/{group_id}/schedules", response_model=ScheduleOut, status_code=status.HTTP_201_CREATED)
@app.post("/orchestration/scaling-groups/{group_id}/schedules", response_model=ScheduleOut, status_code=status.HTTP_201_CREATED)
def create_group_schedule(user: Caller("schedule:create"), group_id: str, data: ScheduleIn, db: DB):
    """At each of these times the group gets these limits and this number of servers."""
    return _add_child(db, user, group_id, GroupSchedule, schedules.MAX, "schedules", **data.model_dump(),
                      next_at=schedules.following(data.cron, data.timezone, datetime.now(timezone.utc)))


@app.get("/scaling-groups/{group_id}/schedules/{schedule_id}", response_model=ScheduleOut)
@app.get("/orchestration/scaling-groups/{group_id}/schedules/{schedule_id}", response_model=ScheduleOut)
def get_group_schedule(user: Caller("schedule:list"), group_id: str, schedule_id: str, db: DB):
    return _child(db, user, group_id, GroupSchedule, schedule_id)


@app.delete("/scaling-groups/{group_id}/schedules/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT)
@app.delete("/orchestration/scaling-groups/{group_id}/schedules/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_group_schedule(user: Caller("schedule:delete"), group_id: str, schedule_id: str, db: DB):
    """The limits that it set stay as they are."""
    _drop_child(db, user, group_id, GroupSchedule, schedule_id, "schedules")


class WebhookIn(StepFields):
    name: GroupName | None = None
    change: Literal["add", "remove"]


class WebhookOut(BaseModel):
    id: str
    group_id: str
    name: str | None
    change: str
    amount: int
    unit: str
    last_called_at: datetime | None
    last_result: str | None   # `requested`, or why the group did not change
    created_at: datetime

    class Config:
        from_attributes = True


class NewWebhookOut(WebhookOut):
    url: str   # shown this once


@app.get("/scaling-groups/{group_id}/webhooks", response_model=list[WebhookOut])
@app.get("/orchestration/scaling-groups/{group_id}/webhooks", response_model=list[WebhookOut])
def list_group_webhooks(user: Caller("webhook:list"), group_id: str, db: DB):
    return _own_group(db, user, group_id).webhooks


@app.post("/scaling-groups/{group_id}/webhooks", response_model=NewWebhookOut, status_code=status.HTTP_201_CREATED)
@app.post("/orchestration/scaling-groups/{group_id}/webhooks", response_model=NewWebhookOut, status_code=status.HTTP_201_CREATED)
def create_group_webhook(user: Caller("webhook:create"), group_id: str, data: WebhookIn, db: DB, request: Request):
    """An address for a program without an account: a POST to it makes this one change, within the limits and the cooldown of the group."""
    token, kept = webhooks.new()
    made = _add_child(db, user, group_id, GroupWebhook, webhooks.MAX, "webhooks", **data.model_dump(), token_hash=kept)
    try:
        base = scaling.catalog.public_url("orchestration")
    except scaling.catalog.CatalogError as exc:
        log.warning("the public address of orchestration is not known: %s", exc)
        base = str(request.base_url)
    return NewWebhookOut(**WebhookOut.model_validate(made).model_dump(), url=f"{base.rstrip('/')}/scaling-webhooks/{token}")


@app.delete("/scaling-groups/{group_id}/webhooks/{webhook_id}", status_code=status.HTTP_204_NO_CONTENT)
@app.delete("/orchestration/scaling-groups/{group_id}/webhooks/{webhook_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_group_webhook(user: Caller("webhook:delete"), group_id: str, webhook_id: str, db: DB):
    _drop_child(db, user, group_id, GroupWebhook, webhook_id, "webhooks")


@app.post("/scaling-webhooks/{token}", status_code=status.HTTP_202_ACCEPTED)
def call_webhook(token: str):
    """Without a login: the address is the secret. 409 says why the group does not change now."""
    try:
        _scaled(webhooks.call, token)
    except webhooks.TooMany as exc:
        raise HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": str(exc.wait)}) from exc
    except HTTPException as exc:
        raise HTTPException(status_code=409 if exc.status_code == 400 else exc.status_code, detail=exc.detail) from exc
    return {"status": "requested"}


class ScalingEventIn(BaseModel):
    action: str = Field(pattern="^(scale_out|scale_in)$")
    reason: str | None = None
    server_id: str | None = None
    server_name: str | None = None
    avg_cpu_before: float | None = None
    instance_count_before: int | None = None
    instance_count_after: int | None = None


@app.post("/scaling-groups/{group_id}/history", status_code=status.HTTP_201_CREATED)
@app.post("/orchestration/scaling-groups/{group_id}/history", status_code=status.HTTP_201_CREATED)
def record_scaling_event(admin: Annotated[dict, Depends(require_user_or_internal)], group_id: str, data: ScalingEventIn, db: DB):
    """Called by an orchestration-worker from before 2.0 after it scaled, as during an upgrade: logs history, syncs instances and cooldown timestamps.

    Only the worker (the internal token without a stated caller) records; users scale through the manual routes.
    """
    if admin.get("sub") != "internal":
        raise HTTPException(status_code=403, detail="internal callers only")
    group = _own_group(db, admin, group_id)
    now = datetime.now(timezone.utc)
    if data.action == "scale_out":
        group.last_scale_out_at = now
        if data.server_id and data.server_id not in {i.server_id for i in group.instances}:   # the worker may tell it twice
            db.add(ScalingGroupInstance(group_id=group.id, server_id=data.server_id,
                                        server_name=data.server_name or data.server_id, status="active"))
    else:
        group.last_scale_in_at = now
        if data.server_id:
            for inst in [i for i in group.instances if i.server_id == data.server_id]:
                db.delete(inst)
    db.add(ScalingHistory(group_id=group.id, **data.model_dump(exclude={"server_name"})))
    db.commit()
    db.refresh(group)
    group.desired_instances = min(max(group.server_count, group.min_instances), group.max_instances)   # else the upkeep undoes it
    db.commit()
    return {"status": "recorded"}


class ScaleRequest(StepFields):
    project_id: str
    action: Literal["scale_out", "scale_in"]
    reason: str = Field(max_length=255)


def _by(data: StepFields) -> dict:
    return {"by": data.amount if data.action == "scale_out" else -data.amount, "percent": data.unit == "percent"}


@app.post("/internal/scaling-groups/{group_id}/scale", status_code=status.HTTP_202_ACCEPTED)
def request_scaling(admin: AdminOrInternal, group_id: str, data: ScaleRequest, db: DB):
    """An alarm of the project wants more or fewer servers. 409 when the group does not change now, with the reason."""
    group = db.get(ScalingGroup, group_id)
    if not group or group.project_id != data.project_id:
        raise HTTPException(status_code=404, detail="Scaling group not found")
    db.rollback()
    try:
        scaling.change(group_id, data.reason, **_by(data), automatic=True)
    except scaling.Refused as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "requested"}


class Change(StepFields):
    action: Literal["scale_out", "scale_in"]
    reason: str = Field(max_length=255)
    count: int   # the servers of the group that the worker saw
    avg_cpu: float | None = None


@app.post("/internal/scaling-groups/{group_id}/change")
def change_group(admin: AdminOrInternal, group_id: str, data: Change, db: DB):
    """What orchestration-worker decided. 409 when the group is no longer as the worker saw it."""
    ref = _own_group(db, admin, group_id).id
    db.rollback()
    _scaled(scaling.change, ref, data.reason, **_by(data), cpu=data.avg_cpu, automatic=True, seen=data.count)
    return {"status": "done"}


@app.post("/internal/scaling-groups/{group_id}/tend")
def tend_group(admin: AdminOrInternal, group_id: str, db: DB):
    """The upkeep of one group, and how it is afterwards."""
    schedules.run_due(group_id)
    _scaled(scaling.tend, group_id)
    group = db.get(ScalingGroup, group_id)
    if not group or group.status == "deleting":
        return {"group": None, "instances": []}
    return {"group": ScalingGroupOut.model_validate(group), "instances": [ScalingGroupInstanceOut.model_validate(i) for i in group.instances]}


from . import scaling, schedules, stacks, webhooks  # noqa: E402  (they import Base/DB from here, so they must come last)
app.include_router(stacks.router)

try:
    from shared.metrics import setup_metrics
    setup_metrics(app, "orchestration-api")
except Exception:  # best-effort: /metrics is optional, the API must still start
    pass

@app.get("/health")
def health_check():
    return {"status": "ok", "service": "orchestration-api"}
