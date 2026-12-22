from __future__ import annotations
import os
from shared.config import load_service_config
load_service_config("object-store-api")

"""
cloudx Object Store API (swift/s3-compatible)
==============================================

Manages buckets, objects, and bucket-types for multi-tenant object storage.
"""

import json
import logging
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request, UploadFile, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .drivers.filesystem import PathEscape
from pydantic import BaseModel, Field
from sqlalchemy import DateTime, ForeignKey, Integer, String, create_engine, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker


from shared import policy
from shared.auth_middleware import CurrentUser, OptionalAuth
from shared.schema import require_schema
from shared.request_id_middleware import RequestIDMiddleware
from shared.cors import cors_origins
from shared import dns_names, domain_scope
from shared.domain import visible_projects

# ── Config ────────────────────────────────────────────────────────────────────

DATABASE_URL = os.getenv("DATABASE_URL",
    "postgresql+psycopg://cloudx:cloudx@127.0.0.1:5432/cloudx")
LOG_LEVEL    = os.getenv("LOG_LEVEL", "INFO")

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(name)s] %(levelname)s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("object-store-api")

# ── Database ──────────────────────────────────────────────────────────────────

engine = create_engine(DATABASE_URL, pool_pre_ping=True, pool_size=5)
SessionLocal = sessionmaker(bind=engine)


class Base(DeclarativeBase):
    pass


def new_id() -> str:
    return str(uuid.uuid4())


def now() -> datetime:
    return datetime.utcnow()


# ── Models ────────────────────────────────────────────────────────────────────

class BucketType(Base):
    __tablename__ = "object_store_bucket_types"

    id:           Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name:         Mapped[str] = mapped_column(String, unique=True, index=True)
    driver:       Mapped[str] = mapped_column(String)  # s3 | filesystem
    config:       Mapped[str] = mapped_column(String, default="{}")  # JSON
    description:  Mapped[str | None] = mapped_column(String, nullable=True)
    created_at:   Mapped[datetime] = mapped_column(DateTime, default=now)


class Bucket(Base):
    __tablename__ = "object_store_buckets"

    id:              Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name:            Mapped[str] = mapped_column(String, index=True)
    backend_name:    Mapped[str | None] = mapped_column(String, nullable=True)  # None: made before 1.0.26, the backend has it as `name`
    project_id:      Mapped[str] = mapped_column(String, index=True)
    bucket_type_id:  Mapped[str] = mapped_column(String, ForeignKey("object_store_bucket_types.id"))
    visibility:      Mapped[str] = mapped_column(String, default="private")  # private | public-read
    status:          Mapped[str] = mapped_column(String, default="active")   # active | error | deleting
    size_bytes:      Mapped[int] = mapped_column(Integer, default=0)
    object_count:    Mapped[int] = mapped_column(Integer, default=0)
    created_at:      Mapped[datetime] = mapped_column(DateTime, default=now)


class ObjectMeta(Base):
    __tablename__ = "object_store_objects"

    id:           Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    bucket_id:    Mapped[str] = mapped_column(String, ForeignKey("object_store_buckets.id", ondelete="CASCADE"))
    key:          Mapped[str] = mapped_column(String, index=True)
    size:         Mapped[int] = mapped_column(Integer, default=0)
    content_type: Mapped[str] = mapped_column(String, default="application/octet-stream")
    created_at:   Mapped[datetime] = mapped_column(DateTime, default=now)


# ── Schemas ───────────────────────────────────────────────────────────────────

class BucketTypeIn(BaseModel):
    name: str
    driver: str = Field(..., pattern="^(s3|filesystem)$")
    config: dict = Field(default_factory=dict)
    description: str | None = None


class BucketIn(BaseModel):
    name: str = Field(..., pattern=r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")  # no '.', '/', '..'
    bucket_type_id: str | None = None
    visibility: str = Field(default="private", pattern="^(private|public-read)$")


class BucketUpdateIn(BaseModel):
    visibility: str = Field(..., pattern="^(private|public-read)$")


# ── FastAPI app ───────────────────────────────────────────────────────────────

app = FastAPI(title="cloudx object-store-api", version="1.0.0")


@app.exception_handler(PathEscape)
async def _bad_name(_: Request, exc: PathEscape):
    return JSONResponse(status_code=400, content={"detail": str(exc)})

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
)
if RequestIDMiddleware:
    app.add_middleware(RequestIDMiddleware)


# ── DB dependency ─────────────────────────────────────────────────────────────

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


DB = Annotated[Session, Depends(get_db)]


@app.on_event("startup")
def startup():
    require_schema(engine, "object_store")



# ── Helpers ───────────────────────────────────────────────────────────────────

# Internal networks that are allowed to access private buckets.
_INTERNAL_CIDRS = [
    "192.168.12.",   # tenant subnet
    "172.17.",       # docker internal
    "127.",          # loopback / inter-service
    "10.",           # docker bridge variants
]


def _classify_source(request: Request) -> str:
    """Classify request source as INTERNAL or EXTERNAL based on IP."""
    src_ip = request.client.host if request.client else "127.0.0.1"
    forwarded = request.headers.get("x-forwarded-for")
    # Trust X-Forwarded-For only from a local proxy, and take the LAST hop (what the proxy appended;
    # the first entries are client-supplied and can be spoofed).
    if forwarded and src_ip.startswith(("127.", "::1")):
        src_ip = forwarded.split(",")[-1].strip()
    for prefix in _INTERNAL_CIDRS:
        if src_ip.startswith(prefix):
            return "INTERNAL"
    return "EXTERNAL"


def _enforce_network_scope(request: Request, bucket: Bucket, current: dict | None):
    """Apply S3-parity access control with network scope enforcement.
    
    public-read  → allow from any network (auth optional)
    private + EXTERNAL source → 403 always
    private + INTERNAL + no auth → 401
    private + INTERNAL + auth → allow
    """
    if bucket.visibility == "public-read":
        return
    scope = _classify_source(request)
    if scope == "EXTERNAL":
        raise HTTPException(status_code=403, detail="access denied: private bucket not accessible from external network")
    if not current:
        raise HTTPException(status_code=401, detail="authentication required: provide X-Auth-Token or access key headers")


def _get_driver(bucket_type: BucketType):
    """Instantiate the correct storage driver from a bucket_type record."""
    from .drivers import get_driver
    driver_cls = get_driver(bucket_type.driver)
    config = json.loads(bucket_type.config) if bucket_type.config else {}
    return driver_cls(config)


def _backend(b: Bucket) -> str:
    """The bucket's name in the storage backend."""
    return b.backend_name or b.name


def _sharing(db: Session, b: Bucket) -> list[str]:
    """Ids of the other buckets in the same backend bucket: before 1.0.26 buckets of one name shared it, whatever their project."""
    if b.backend_name:
        return []
    return [i for (i,) in db.query(Bucket.id).filter(Bucket.id != b.id, Bucket.name == b.name, Bucket.backend_name.is_(None))]


def _held_by_another(db: Session, b: Bucket, key: str) -> bool:
    ids = _sharing(db, b)
    return bool(ids) and db.query(ObjectMeta).filter(ObjectMeta.bucket_id.in_(ids), ObjectMeta.key == key).first() is not None


SHARED_KEY = "another bucket of this name already holds this key (both were made before 1.0.26); use a new bucket"

GATEWAY_BASE_URL = os.getenv("GATEWAY_BASE_URL", "http://192.168.18.80:8080")


def _bucket_to_dict(b: Bucket, bt: BucketType | None = None) -> dict:
    out = {
        "id": b.id,
        "name": b.name,
        "project_id": b.project_id,
        "bucket_type_id": b.bucket_type_id,
        "visibility": b.visibility,
        "endpoint_url": f"{GATEWAY_BASE_URL}/storage/{b.name}/",
        "status": b.status,
        "size_bytes": b.size_bytes,
        "object_count": b.object_count,
        "created_at": b.created_at.isoformat() if b.created_at else None,
    }
    if bt:
        out["bucket_type"] = {
            "id": bt.id,
            "name": bt.name,
            "driver": bt.driver,
        }
    return out


def _object_to_dict(o: ObjectMeta) -> dict:
    return {
        "id": o.id,
        "bucket_id": o.bucket_id,
        "key": o.key,
        "size": o.size,
        "content_type": o.content_type,
        "created_at": o.created_at.isoformat() if o.created_at else None,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# Admin: Bucket Types
# ═══════════════════════════════════════════════════════════════════════════════

@app.post("/admin/bucket-types", status_code=201)
def create_bucket_type(
    payload: BucketTypeIn,
    _: Annotated[dict, Depends(policy.require("object-store:bucket-type:create"))],
    db: DB,
):
    if db.query(BucketType).filter_by(name=payload.name).first():
        raise HTTPException(status_code=409, detail="bucket type already exists")
    bt = BucketType(
        name=payload.name,
        driver=payload.driver,
        config=json.dumps(payload.config),
        description=payload.description,
    )
    db.add(bt)
    db.commit()
    return {"id": bt.id, "name": bt.name, "driver": bt.driver, "config": payload.config}


@app.get("/admin/bucket-types")
def list_bucket_types(current: CurrentUser, db: DB):
    rows = db.query(BucketType).all()
    admin = current.get("role") == "admin"  # config may hold S3 credentials
    return {
        "bucket_types": [
            {"id": r.id, "name": r.name, "driver": r.driver,
             "config": (json.loads(r.config) if r.config else {}) if admin else {},
             "description": r.description}
            for r in rows
        ]
    }


@app.get("/admin/bucket-types/{ref}")
def show_bucket_type(ref: str, current: CurrentUser, db: DB):
    bt = db.query(BucketType).filter_by(id=ref).first()
    if not bt:
        raise HTTPException(status_code=404, detail="bucket type not found")
    return {
        "id": bt.id, "name": bt.name, "driver": bt.driver,
        "config": (json.loads(bt.config) if bt.config else {}) if current.get("role") == "admin" else {},
        "description": bt.description,
    }


@app.delete("/admin/bucket-types/{ref}", status_code=204)
def delete_bucket_type(
    ref: str,
    _: Annotated[dict, Depends(policy.require("object-store:bucket-type:delete"))],
    db: DB,
):
    bt = db.query(BucketType).filter_by(id=ref).first()
    if not bt:
        raise HTTPException(status_code=404, detail="bucket type not found")
    # Prevent deletion if buckets still reference it
    if db.query(Bucket).filter_by(bucket_type_id=ref).first():
        raise HTTPException(status_code=409, detail="bucket type still in use")
    db.delete(bt)
    db.commit()
    return


# ═══════════════════════════════════════════════════════════════════════════════
# User: Buckets
# ═══════════════════════════════════════════════════════════════════════════════

@app.post("/buckets", status_code=201)
def create_bucket(payload: BucketIn, current: CurrentUser, db: DB):
    project_id = _own_project(current)
    if not project_id:   # before the backend bucket is made (domain_scope would only stop the row)
        raise HTTPException(status_code=400, detail=domain_scope.CREATE_REFUSED)
    if payload.bucket_type_id:
        bt = db.query(BucketType).filter_by(id=payload.bucket_type_id).first()
    else:
        bt = db.query(BucketType).first()
    if not bt:
        raise HTTPException(status_code=404, detail="no bucket type available")

    # Name uniqueness per project
    if db.query(Bucket).filter_by(name=payload.name, project_id=project_id).first():
        raise HTTPException(status_code=409, detail="bucket name already exists in this project")

    # the backend bucket is named after the id: the name is only unique in its project
    bucket_id = new_id()
    driver = _get_driver(bt)
    try:
        driver.create_bucket(f"cx-{bucket_id}")
    except Exception as exc:
        log.error("Failed to create backend bucket %s: %s", payload.name, exc)
        raise HTTPException(status_code=502, detail=f"backend driver error: {exc}")

    b = Bucket(
        id=bucket_id,
        name=payload.name,
        backend_name=f"cx-{bucket_id}",
        project_id=project_id,
        bucket_type_id=bt.id,
        visibility=payload.visibility,
    )

    db.add(b)
    db.commit()
    dns_names.register(f"bucket:{b.id}", project_id, dns_names.bucket_fqdn(b.name, project_id, dns_names.base()), "A", [dns_names.public_address()])
    return _bucket_to_dict(b, bt)


@app.get("/buckets")
def list_buckets(current: CurrentUser, db: DB):
    own = _own_project(current)
    ids = [own] if own else _domain_projects(current)
    rows = db.query(Bucket).filter(Bucket.project_id.in_(ids)).all() if ids else []
    return {"buckets": [_bucket_to_dict(r) for r in rows]}


@app.get("/buckets/{name}")
def show_bucket(name: str, current: CurrentUser, db: DB):
    b = _find_bucket(db, name, current)
    if not b:
        raise HTTPException(status_code=404, detail="bucket not found")
    bt = db.query(BucketType).filter_by(id=b.bucket_type_id).first()
    return _bucket_to_dict(b, bt)


@app.patch("/buckets/{name}")
def update_bucket(name: str, payload: BucketUpdateIn, current: CurrentUser, db: DB):
    b = _find_bucket(db, name, current)
    if not b:
        raise HTTPException(status_code=404, detail="bucket not found")

    if payload.visibility is not None and payload.visibility != b.visibility:
        b.visibility = payload.visibility

    db.commit()
    bt = db.query(BucketType).filter_by(id=b.bucket_type_id).first()
    return _bucket_to_dict(b, bt)


@app.delete("/buckets/{name}")
def delete_bucket(name: str, current: CurrentUser, db: DB):
    b = _find_bucket(db, name, current)
    if not b:
        raise HTTPException(status_code=404, detail="bucket not found")

    bt = db.query(BucketType).filter_by(id=b.bucket_type_id).first()
    driver = _get_driver(bt)

    # Cascade delete all objects inside this bucket from storage driver
    objs = db.query(ObjectMeta).filter_by(bucket_id=b.id).all()
    for obj in objs:
        if _held_by_another(db, b, obj.key):
            continue
        try:
            driver.delete_object(_backend(b), obj.key)
        except Exception as exc:
            log.warning("Backend delete object %s/%s: %s (continuing)", name, obj.key, exc)

    # Delete object records from DB and flush to prevent FK constraint error
    db.query(ObjectMeta).filter_by(bucket_id=b.id).delete(synchronize_session=False)
    db.flush()

    if not _sharing(db, b):
        try:
            driver.delete_bucket(_backend(b))
        except Exception as exc:
            log.warning("Backend delete bucket %s: %s (continuing)", name, exc)

    db.delete(b)
    db.commit()
    dns_names.unregister(f"bucket:{b.id}")
    return {"status": "deleted", "name": name}


# ═══════════════════════════════════════════════════════════════════════════════
# User: Objects
# ═══════════════════════════════════════════════════════════════════════════════

def _own_project(current: dict) -> str:
    return current.get("project_id") or current.get("tenant_id") or ""   # "" for a domain token


def _domain_projects(current: dict) -> list[str]:
    """The projects a domain-scoped token covers (its domain only, also for an admin); [] for any other token."""
    return (visible_projects(current) or []) if current.get("scope_type") == "domain" else []


def _find_bucket(db: Session, name: str, current: dict) -> Bucket | None:
    """The caller's bucket called `name`: in its project, or for a domain token in one project of the domain."""
    own = _own_project(current)
    ids = [own] if own else _domain_projects(current)
    if not ids:
        return None
    rows = db.query(Bucket).filter(Bucket.name == name, Bucket.project_id.in_(ids)).limit(2).all()
    if len(rows) > 1:
        raise HTTPException(status_code=409, detail="bucket name is used by several projects of the domain; use a project-scoped token")
    return rows[0] if rows else None


def _public_bucket(name: str, db: Session) -> Bucket | None:
    """The oldest, so a project cannot put its own bucket behind the URL of another project's."""
    return db.query(Bucket).filter_by(name=name, visibility="public-read").order_by(Bucket.created_at).first()


def _get_bucket_for_read(name: str, current: dict | None, db: DB) -> Bucket:
    if current:
        is_admin = (current.get("is_admin", False) or current.get("role") == "admin") and current.get("scope_type") != "domain"
        b = _find_bucket(db, name, current)
        if b:
            return b
        if is_admin:
            b = db.query(Bucket).filter_by(name=name).first()
            if b:
                return b
        b = _public_bucket(name, db)
        if b:
            return b
        raise HTTPException(status_code=404, detail="bucket not found")
    else:
        b = _public_bucket(name, db) or db.query(Bucket).filter_by(name=name).first()
        if not b:
            raise HTTPException(status_code=404, detail="bucket not found")
        if b.visibility != "public-read":
            # ponytail: defer auth error — let _enforce_network_scope decide 403 vs 401
            return b
        return b


@app.get("/buckets/{name}/objects")
def list_objects(name: str, request: Request, prefix: str = "", limit: int = 1000, current: OptionalAuth = None, db: DB = None):
    b = _get_bucket_for_read(name, current, db)
    _enforce_network_scope(request, b, current)

    # Prefer DB metadata; fallback to driver list for drift
    db_objs = db.query(ObjectMeta).filter(
        ObjectMeta.bucket_id == b.id,
        ObjectMeta.key.startswith(prefix),
    ).limit(limit).all()

    return {"objects": [_object_to_dict(o) for o in db_objs]}


@app.put("/buckets/{name}/objects/{key:path}")
def put_object(name: str, key: str, file: UploadFile, current: CurrentUser, db: DB):
    b = _find_bucket(db, name, current)
    if not b:
        raise HTTPException(status_code=404, detail="bucket not found")
    if _held_by_another(db, b, key):
        raise HTTPException(status_code=409, detail=SHARED_KEY)

    bt = db.query(BucketType).filter_by(id=b.bucket_type_id).first()
    driver = _get_driver(bt)

    body = file.file
    size = 0
    if hasattr(body, "seek") and hasattr(body, "tell"):
        body.seek(0, 2)
        size = body.tell()
        body.seek(0)

    try:
        driver.put_object(_backend(b), key, body, size=size)
    except Exception as exc:
        log.error("Failed to upload object %s/%s: %s", name, key, exc)
        raise HTTPException(status_code=502, detail=f"backend upload error: {exc}")

    # Upsert DB record
    existing = db.query(ObjectMeta).filter_by(bucket_id=b.id, key=key).first()
    if existing:
        existing.size = size
        existing.content_type = file.content_type or "application/octet-stream"
    else:
        existing = ObjectMeta(
            bucket_id=b.id,
            key=key,
            size=size,
            content_type=file.content_type or "application/octet-stream",
        )
        db.add(existing)
        b.object_count += 1

    b.size_bytes += size
    db.commit()
    return _object_to_dict(existing)


@app.get("/buckets/{name}/objects/{key:path}")
def get_object(name: str, key: str, request: Request, current: OptionalAuth = None, db: DB = None):
    b = _get_bucket_for_read(name, current, db)
    _enforce_network_scope(request, b, current)

    obj_meta = db.query(ObjectMeta).filter_by(bucket_id=b.id, key=key).first()
    if not obj_meta:
        raise HTTPException(status_code=404, detail="object not found")
    if _held_by_another(db, b, key):
        raise HTTPException(status_code=409, detail=SHARED_KEY)

    bt = db.query(BucketType).filter_by(id=b.bucket_type_id).first()
    driver = _get_driver(bt)

    try:
        data = driver.get_object(_backend(b), key)
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="object not found")
    except Exception as exc:
        log.error("Failed to download object %s/%s: %s", name, key, exc)
        raise HTTPException(status_code=502, detail=f"backend download error: {exc}")

    if isinstance(data, str):
        data = data.encode("utf-8")

    media_type = obj_meta.content_type or "application/octet-stream"

    # the type is the uploader's choice: a page is shown without scripts and in an origin of its own
    return Response(content=data, media_type=media_type,
                    headers={"Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff"})


@app.delete("/buckets/{name}/objects/{key:path}")
def delete_object(name: str, key: str, current: CurrentUser, db: DB):
    b = _find_bucket(db, name, current)
    if not b:
        raise HTTPException(status_code=404, detail="bucket not found")

    bt = db.query(BucketType).filter_by(id=b.bucket_type_id).first()
    driver = _get_driver(bt)

    existing = db.query(ObjectMeta).filter_by(bucket_id=b.id, key=key).first()
    if existing and not _held_by_another(db, b, key):
        try:
            driver.delete_object(_backend(b), key)
        except Exception as exc:
            log.warning("Backend delete object %s/%s: %s", name, key, exc)

    if existing:
        b.size_bytes = max(0, b.size_bytes - existing.size)
        b.object_count = max(0, b.object_count - 1)
        db.delete(existing)
        db.commit()

    return {"status": "deleted", "bucket": name, "key": key}


# ═══════════════════════════════════════════════════════════════════════════════
# Health
# ═══════════════════════════════════════════════════════════════════════════════

try:
    from shared.metrics import setup_metrics
    setup_metrics(app, "object-store-api")
except Exception:  # best-effort: /metrics is optional, the API must still start
    pass

@app.get("/health")
def health():
    return {"status": "ok", "service": "object-store-api"}


@app.get("/healthcheck")
def healthcheck(db: DB):
    try:
        db.execute(text("SELECT 1"))
        return {"status": "ok", "checks": {"db": True}}
    except Exception as exc:
        return {"status": "error", "checks": {"db": False, "error": str(exc)}}
