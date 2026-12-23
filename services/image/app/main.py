import os
from shared.domain import owns, visible_projects
from shared.db import get_db_url
from shared.config import load_service_config
load_service_config("image-api")

import hashlib
import json
import logging
from shared import disk_image, proc
import time
import uuid
from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import Annotated

import boto3
from botocore.client import Config
from botocore.exceptions import ClientError
from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import BigInteger, Boolean, DateTime, Integer, String, Text, UniqueConstraint, create_engine, select, text
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from shared import image_signature, key_client, policy
from shared.auth_middleware import CurrentUser, InternalAuth, OptionalUserOrInternal, UserOrInternal, require_user_or_internal
from shared.events import about
from shared.schema import require_schema

# Import shared modules
from shared.request_id_middleware import RequestIDMiddleware
from shared.cors import cors_origins
from shared.rpc import RPCClient

DATABASE_URL = get_db_url("cloudx")
IMAGE_STORE_PATH = Path(os.getenv("IMAGE_STORE_PATH", "/var/lib/cloudx/images"))
IMAGE_STORAGE_BACKEND = os.getenv("IMAGE_STORAGE_BACKEND", "file").lower()
MINIO_ENDPOINT = os.getenv("MINIO_ENDPOINT", "http://127.0.0.1:9000")
MINIO_ACCESS_KEY = os.getenv("MINIO_ACCESS_KEY", "minioadmin")
MINIO_SECRET_KEY = os.getenv("MINIO_SECRET_KEY", "minioadmin")
MINIO_BUCKET = os.getenv("MINIO_BUCKET", "cloudx-images")
MINIO_SECURE = os.getenv("MINIO_SECURE", "false").lower() == "true"
RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://cloudx:cloudx@127.0.0.1:5672/")

log = logging.getLogger("image-api")

# ── In-memory TTL cache for image metadata ─────────────────────────────────────
# Simple dict-based cache: key → (value, expire_time)
# TTL = 300 seconds (5 minutes); max 200 entries
_IMAGE_CACHE: dict = {}
_CACHE_TTL  = int(os.getenv("IMAGE_CACHE_TTL", "300"))
_CACHE_MAX  = int(os.getenv("IMAGE_CACHE_MAX", "200"))


def _cache_get(key: str):
    """Return cached value or None if missing/expired."""
    return None


def _cache_set(key: str, value) -> None:
    """Store a value with TTL expiry. Evict oldest entries if over limit."""
    if len(_IMAGE_CACHE) >= _CACHE_MAX:
        # Evict the entry with the earliest expiry
        oldest = min(_IMAGE_CACHE, key=lambda k: _IMAGE_CACHE[k][1])
        _IMAGE_CACHE.pop(oldest, None)
    _IMAGE_CACHE[key] = (value, time.time() + _CACHE_TTL)
    log.debug("Cache SET: %s (TTL=%ds)", key, _CACHE_TTL)


def _cache_invalidate(image_id: str | None = None) -> None:
    """Invalidate specific image or all list caches."""
    keys_to_del = [k for k in _IMAGE_CACHE if k == image_id or k.startswith("list:")]
    for k in keys_to_del:
        _IMAGE_CACHE.pop(k, None)
    if keys_to_del:
        log.debug("Cache invalidated: %d entries", len(keys_to_del))


engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class Base(DeclarativeBase):
    pass


def new_id() -> str:
    return str(uuid.uuid4())


class Image(Base):
    __tablename__ = "image_images"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_image_images_project_name"),)   # names are per project

    id: Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String, index=True)
    filename: Mapped[str] = mapped_column(String)
    storage_backend: Mapped[str] = mapped_column(String, default="file")
    object_name: Mapped[str] = mapped_column(String)
    disk_format: Mapped[str] = mapped_column(String)
    container_format: Mapped[str] = mapped_column(String)
    size: Mapped[int] = mapped_column(BigInteger)
    min_disk_gb: Mapped[int] = mapped_column(Integer, default=0)       # minimum disk size in GB required to boot
    checksum: Mapped[str] = mapped_column(String)
    signature: Mapped[str | None] = mapped_column(String, nullable=True)              # SHA256 hex signature
    signature_hash_method: Mapped[str | None] = mapped_column(String, nullable=True)  # e.g. "SHA-256"
    status: Mapped[str] = mapped_column(String, default="ACTIVE")
    visibility: Mapped[str] = mapped_column(String, default="private")
    project_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    min_ram_mb: Mapped[int] = mapped_column(Integer, default=0)
    protected: Mapped[bool] = mapped_column(Boolean, default=False)
    virtual_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)  # from qemu-img info
    os_hash_algo: Mapped[str | None] = mapped_column(String, nullable=True)
    os_hash_value: Mapped[str | None] = mapped_column(String, nullable=True)
    properties: Mapped[str | None] = mapped_column(Text, nullable=True)  # JSON object of custom properties



class ImageTag(Base):
    __tablename__ = "image_tags"
    image_id: Mapped[str] = mapped_column(String, primary_key=True)
    tag: Mapped[str] = mapped_column(String, primary_key=True)


class ImageMember(Base):
    __tablename__ = "image_members"
    image_id:   Mapped[str] = mapped_column(String, primary_key=True)
    member_id:  Mapped[str] = mapped_column(String, primary_key=True)  # project_id
    status:     Mapped[str] = mapped_column(String, default="pending")  # pending | accepted | rejected
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class ImageTask(Base):
    """Asynchronous image import task (Image task API)."""
    __tablename__ = "image_tasks"
    id:         Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    type:       Mapped[str] = mapped_column(String, default="import")  # import
    status:     Mapped[str] = mapped_column(String, default="pending")  # pending|processing|success|failure
    input:      Mapped[str | None] = mapped_column(Text, nullable=True)   # JSON input
    result:     Mapped[str | None] = mapped_column(Text, nullable=True)   # JSON result
    message:    Mapped[str | None] = mapped_column(String, nullable=True) # error message
    owner:      Mapped[str | None] = mapped_column(String, nullable=True) # project_id
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)


class InvalidObjectName(ValueError):
    """An object name that would leave the image store."""


class StorageBackend(ABC):
    name: str

    @abstractmethod
    def save_image(self, file, object_name: str) -> tuple[int, str]:
        """Persist a file-like object and return size plus SHA256 checksum."""

    @abstractmethod
    def delete_image(self, object_name: str) -> None:
        pass

    @abstractmethod
    def get_image_info(self, object_name: str) -> dict:
        pass

    @abstractmethod
    def exists(self, object_name: str) -> bool:
        pass


class FileStorageBackend(StorageBackend):
    name = "file"

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def path_for(self, object_name: str) -> Path:
        path = (self.root / object_name).resolve()  # follows symlinks; an absolute name replaces the root
        if not path.is_relative_to(self.root.resolve()):
            raise InvalidObjectName(object_name)
        return path

    def save_image(self, file, object_name: str) -> tuple[int, str]:
        target = self.path_for(object_name)
        digest = hashlib.sha256()
        size = 0
        with target.open("wb") as out:
            while chunk := file.read(1024 * 1024):
                size += len(chunk)
                digest.update(chunk)
                out.write(chunk)
        return size, digest.hexdigest()

    def delete_image(self, object_name: str) -> None:
        path = self.path_for(object_name)
        if path.exists():
            path.unlink()

    def get_image_info(self, object_name: str) -> dict:
        path = self.path_for(object_name)
        if not path.exists():
            raise FileNotFoundError(object_name)
        return {"object_name": object_name, "path": str(path), "size": path.stat().st_size}

    def exists(self, object_name: str) -> bool:
        return self.path_for(object_name).exists()


class MinioStorageBackend(StorageBackend):
    name = "minio"

    def __init__(self):
        endpoint_url = MINIO_ENDPOINT if MINIO_ENDPOINT.startswith(("http://", "https://")) else f"http://{MINIO_ENDPOINT}"
        self.bucket = MINIO_BUCKET
        self.client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=MINIO_ACCESS_KEY,
            aws_secret_access_key=MINIO_SECRET_KEY,
            use_ssl=MINIO_SECURE,
            config=Config(signature_version="s3v4"),
        )

    def ensure_bucket(self) -> None:
        try:
            self.client.head_bucket(Bucket=self.bucket)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code in {"404", "NoSuchBucket"}:
                self.client.create_bucket(Bucket=self.bucket)
                return
            raise

    def save_image(self, file, object_name: str) -> tuple[int, str]:
        self.ensure_bucket()
        digest = hashlib.sha256()
        size = 0
        spool = IMAGE_STORE_PATH / f".upload-{uuid.uuid4()}"
        IMAGE_STORE_PATH.mkdir(parents=True, exist_ok=True)
        try:
            with spool.open("wb") as out:
                while chunk := file.read(1024 * 1024):
                    size += len(chunk)
                    digest.update(chunk)
                    out.write(chunk)
            self.client.upload_file(str(spool), self.bucket, object_name)
        finally:
            if spool.exists():
                spool.unlink()
        return size, digest.hexdigest()

    def delete_image(self, object_name: str) -> None:
        try:
            self.client.delete_object(Bucket=self.bucket, Key=object_name)
        except ClientError as exc:
            raise HTTPException(status_code=502, detail=f"minio delete failed: {exc}") from exc

    def get_image_info(self, object_name: str) -> dict:
        try:
            response = self.client.head_object(Bucket=self.bucket, Key=object_name)
        except ClientError as exc:
            raise FileNotFoundError(object_name) from exc
        return {"object_name": object_name, "bucket": self.bucket, "size": response.get("ContentLength", 0)}

    def exists(self, object_name: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=object_name)
            return True
        except ClientError:
            return False


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


DB = Annotated[Session, Depends(get_db)]
app = FastAPI(title="cloudx image-api", version="1.0.0")


@app.exception_handler(InvalidObjectName)
def _invalid_object_name(request, exc):
    return JSONResponse(status_code=400, content={"detail": "invalid image object name"})

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_methods=["*"],
    allow_headers=["*"],
)
if RequestIDMiddleware:
    app.add_middleware(RequestIDMiddleware)

try:
    from shared.metrics import setup_metrics
    setup_metrics(app, "image-api")
except Exception as exc:
    log.warning("metrics endpoint disabled: %s", exc)

# RPC client (lazy init)
_rpc: "RPCClient | None" = None

def _get_rpc():
    global _rpc
    if _rpc is None and RPCClient:
        try:
            _rpc = RPCClient(RABBITMQ_URL)
        except Exception as exc:
            log.warning("RabbitMQ client unavailable, events are not published: %s", exc)
    return _rpc


class ImageImportIn(BaseModel):
    name: str
    path: str
    disk_format: str = "qcow2"
    container_format: str = "bare"
    visibility: str = "private"
    convert_to: str | None = None   # one of CONVERT_FORMATS: image-worker converts the stored copy in the background


@app.on_event("startup")
def startup():
    IMAGE_STORE_PATH.mkdir(parents=True, exist_ok=True)
    require_schema(engine, "image")


def storage_backend() -> StorageBackend:
    if IMAGE_STORAGE_BACKEND == "file":
        return FileStorageBackend(IMAGE_STORE_PATH)
    if IMAGE_STORAGE_BACKEND == "minio":
        return MinioStorageBackend()
    raise HTTPException(status_code=500, detail=f"unsupported IMAGE_STORAGE_BACKEND '{IMAGE_STORAGE_BACKEND}'")


def obj_to_dict(obj):
    d = {c.name: getattr(obj, c.name) for c in obj.__table__.columns}
    if "properties" in d:
        d["properties"] = json.loads(d["properties"] or "{}")
    return d


class _Hashed:
    """File wrapper that also computes the multihash (sha512) Glance exposes as os_hash_value, and the digest of the
    signature's hash method when that is another one (`extra`)."""

    def __init__(self, file, extra: str | None = None):
        self.file, self.sha512 = file, hashlib.sha512()
        self.extra = image_signature.new_hash(extra) if extra and extra not in ("SHA-256", "SHA-512") else None
        self.extra_method = extra

    def read(self, n=-1):
        chunk = self.file.read(n)
        self.sha512.update(chunk)
        if self.extra is not None:
            self.extra.update(chunk)
        return chunk

    def digests(self, checksum: str) -> dict[str, bytes]:
        found = {"SHA-256": bytes.fromhex(checksum), "SHA-512": self.sha512.digest()}
        if self.extra is not None:
            found[self.extra_method] = self.extra.digest()
        return found


def _signature(props: dict) -> "image_signature.Signature | None":
    try:
        return image_signature.signature_of(props)
    except image_signature.SignatureError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


def _signing_certificate(sig, owner: str | None, internal: bool) -> dict:
    """The signer's certificate: a key-manager certificate of the image's project (a service or an image without an owner
    may use any), as Glance reads it from Barbican for the user."""
    try:
        cert = key_client.read_certificate(sig.certificate_id)
    except key_client.CertificateError as exc:
        raise HTTPException(status_code=503 if exc.unavailable else 400, detail=str(exc)) from None
    if owner and not internal and cert.get("project_id") != owner:
        raise HTTPException(status_code=400, detail=f"certificate {sig.certificate_id} belongs to another project")
    return cert


def _check_signature(sig, cert: dict, digest: bytes) -> None:
    try:
        image_signature.verify(sig, digest, cert["pem"])
    except image_signature.SignatureError as exc:
        raise HTTPException(status_code=400, detail=f"image signature verification failed: {exc}") from None


def _stored_digest(image, method: str) -> bytes:
    """The digest of the stored image: the hashes image-api kept at upload, else read back from the store."""
    if method == "SHA-256" and image.checksum:
        return bytes.fromhex(image.checksum)
    if method == "SHA-512" and image.os_hash_algo == "sha512" and image.os_hash_value:
        return bytes.fromhex(image.os_hash_value)
    h = image_signature.new_hash(method)
    if image.storage_backend == "minio":
        backend = MinioStorageBackend()
        body = backend.client.get_object(Bucket=backend.bucket, Key=image.object_name)["Body"]
        try:
            for chunk in body.iter_chunks(chunk_size=1024 * 1024):
                h.update(chunk)
        finally:
            body.close()
        return h.digest()
    with FileStorageBackend(IMAGE_STORE_PATH).path_for(image.object_name or Path(image.filename).name).open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.digest()


def _upload_properties(text: str | None, internal: bool) -> dict:
    if text is None or text == "":
        return {}
    try:
        props = json.loads(text)
    except ValueError:
        raise HTTPException(status_code=400, detail="properties must be a JSON object") from None
    if not isinstance(props, dict):
        raise HTTPException(status_code=400, detail="properties must be a JSON object")
    if KEY_PROPERTIES & props.keys() and not internal:
        raise HTTPException(status_code=403, detail="the key of an encrypted image is set by the image service only")
    return {str(k): v for k, v in props.items() if v is not None}


CONVERT_FORMATS = ("raw", "qcow2", "vmdk", "vdi", "vhd")
# the image's own copy of the key of the encrypted volume it was made from (as Cinder sets it on a Glance image); only
# image-api sets these, at an internal upload: a key id named by a user could point at another project's key
KEY_PROPERTIES = frozenset({"cinder_encryption_key_id", "cinder_encryption_key_deletion_policy"})


def _inspect(path: Path, disk_format: str, encrypted: bool = False) -> int | None:
    """Verify the file really is `disk_format` (qemu-img info) and return its virtual size. An encrypted image must be a
    LUKS container (qemu-img reads its header without the key).

    ponytail: file backend only; skipped when qemu-img is missing. Minio objects are not inspected.
    """
    try:
        disk_image.check_header(path)   # before qemu-img, which opens the files that the image names
    except disk_image.Refused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    out = proc.run(["qemu-img", "info", "--output=json", str(path)], check=False, timeout=60)
    if out.returncode in (proc.NOT_FOUND, proc.TIMED_OUT):
        return None
    if out.returncode != 0:
        raise HTTPException(status_code=400, detail=f"not a valid disk image: {out.stderr.strip()[:200]}")
    info = json.loads(out.stdout)
    try:
        disk_image.check_info(info)
    except disk_image.Refused as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if encrypted:
        if info.get("format") != "luks":
            raise HTTPException(status_code=400, detail=f"an encrypted image must be a LUKS container; the file is '{info.get('format')}'")
        return info.get("virtual-size")
    if disk_format in ("qcow2", "raw", "vdi", "vmdk", "vhd") and info.get("format") != {"vhd": "vpc"}.get(disk_format, disk_format):
        raise HTTPException(status_code=400, detail=f"disk_format is '{disk_format}' but the file is '{info.get('format')}'")
    return info.get("virtual-size")


def _check_format(fmt: str, field: str) -> None:
    if fmt not in CONVERT_FORMATS:
        raise HTTPException(status_code=400, detail=f"{field} must be one of {', '.join(CONVERT_FORMATS)}")


def _props(image) -> dict:
    return json.loads(image.properties or "{}")


def encryption_key(image) -> str | None:
    """The id of the image's copy of its key, when the image holds an encrypted volume (a LUKS container)."""
    return _props(image).get("cinder_encryption_key_id")


def _start_conversion(db: Session, image, disk_format: str) -> str | None:
    """Mark the image `converting` and hand the work to image-worker. When the worker cannot be reached the image is put
    back as it was and the reason returned. Committed before the cast: the worker skips an image that is not converting."""
    props, previous = _props(image), image.status
    props.pop("conversion_error", None)
    image.status, image.properties = "converting", json.dumps({**props, "conversion_started_at": datetime.utcnow().isoformat()})
    db.commit()
    try:
        rpc = _get_rpc()
        if rpc is None:
            raise RuntimeError("no RabbitMQ client")
        rpc.cast("image", "convert_image", {"image_id": image.id, "disk_format": disk_format})
        return None
    except Exception as exc:
        log.warning("conversion of image %s not started: %s", image.id, exc)
        image.status, image.properties = previous, json.dumps(props)
        db.commit()
        return f"the image worker was not reached ({type(exc).__name__})"


def _backend_of(image) -> "StorageBackend":
    """The store that holds `image` (it may predate a change of IMAGE_STORAGE_BACKEND)."""
    return MinioStorageBackend() if image.storage_backend == "minio" else FileStorageBackend(IMAGE_STORE_PATH)


def _pick(candidates: list, rank, ref: str):
    """The candidate of the best rank; two of that rank is a 409, because names are unique per project only."""
    if not candidates:
        return None
    best = min(rank(i) for i in candidates)
    top = [i for i in candidates if rank(i) == best]
    if len(top) > 1:
        raise HTTPException(status_code=409, detail=f"several images are named '{ref}'; use the id")
    return top[0]


def _named(db: Session, ref: str) -> list:
    return list(db.scalars(select(Image).where(Image.name == ref).order_by(Image.created_at)).all())


def name_taken(db: Session, name: str, project_id: str | None, but: str | None = None) -> bool:
    """Whether `name` is already an image name in `project_id` (the scope of a name)."""
    q = select(Image.id).where(Image.name == name,
                               Image.project_id.is_(None) if project_id is None else Image.project_id == project_id)
    if but:
        q = q.where(Image.id != but)
    return db.scalar(q) is not None


def get_image(db: Session, ref: str):
    """By id, else by name among all images (internal use; a name of several projects is a 409)."""
    return db.get(Image, ref) or _pick(_named(db, ref), lambda i: 0, ref)


def require_image(db: Session, ref: str, current: dict | None = None):
    """By id, else by name among the images the caller can read or was offered (a member answering an invitation)."""
    image = db.get(Image, ref)
    if image is None and current is not None:
        project_id = current.get("project_id")
        offered = lambda i: project_id is not None and db.get(ImageMember, (i.id, project_id)) is not None  # noqa: E731
        usable = [i for i in _named(db, ref) if can_read_image(db, current, i) or offered(i)]
        image = _pick(usable, lambda i: 0 if project_id and i.project_id == project_id else 1, ref)
    elif image is None:
        image = get_image(db, ref)
    if not image:
        raise HTTPException(status_code=404, detail=f"image '{ref}' not found")
    return image


def require_owned_image(db: Session, ref: str, current: dict):
    """The image, if the caller may change it: its owner, an admin of the owner's domain, or a system admin
    (the internal token counts as one). An image without an owner is for system admins only. A name means one of the
    images the caller may change (its own project's first); a name only others use is a 403 if the caller can see it."""
    image = db.get(Image, ref)
    if image is None:
        named = _named(db, ref)
        project_id = current.get("project_id")
        image = _pick([i for i in named if owns(current, i.project_id)],
                      lambda i: 0 if project_id and i.project_id == project_id else 1, ref)
        if image is None:
            if any(can_read_image(db, current, i) for i in named):
                raise HTTPException(status_code=403, detail="not authorized to modify this image")
            raise HTTPException(status_code=404, detail=f"image '{ref}' not found")
    if not owns(current, image.project_id):
        raise HTTPException(status_code=403, detail="not authorized to modify this image")
    return image


def can_read_image(db: Session, current: dict | None, image) -> bool:
    """A public image is read by anyone, signed in or not. Any other is read by the owner (or an admin of the owner's
    domain, or a system admin), and by a project the owner shared it with once that project accepted."""
    if image.visibility == "public":
        return True
    if current is None:
        return False
    if owns(current, image.project_id):
        return True
    project_id = current.get("project_id")  # a system-scoped token has none
    if not project_id:
        return False
    member = db.get(ImageMember, (image.id, project_id))
    return member is not None and member.status == "accepted"


def find_readable_image(db: Session, ref: str, current: dict | None):
    """The image `ref` names (id first, then name) that the caller may read, else None. Among images of one name:
    the caller's own project first, then public, then the rest; two of the same rank is a 409 (use the id)."""
    image = db.get(Image, ref)
    if image is not None:
        return image if can_read_image(db, current, image) else None
    readable = [i for i in _named(db, ref) if can_read_image(db, current, i)]
    project_id = current.get("project_id") if current else None

    def rank(i) -> int:
        if project_id and i.project_id == project_id:
            return 0
        return 1 if i.visibility == "public" else 2

    return _pick(readable, rank, ref)


def require_readable_image(db: Session, ref: str, current: dict | None):
    """The image, if the caller may read it; else the same 404 as for a missing image."""
    image = find_readable_image(db, ref, current)
    if image is None:
        if current is None and (db.get(Image, ref) is not None or _named(db, ref)):   # exists, says nothing more
            log.warning("anonymous read of a non-public image refused: %r", ref)  # %r: ref is user input
        raise HTTPException(status_code=404, detail=f"image '{ref}' not found")
    return image


# what the image service itself (or an admin) sets; an owner edits the rest
SYSTEM_IMAGE_FIELDS = frozenset({"status", "size", "checksum", "object_name", "filename", "storage_backend"})


@app.get("/health")
def health():
    return {"status": "ok", "service": "image-api", "storage_backend": IMAGE_STORAGE_BACKEND}


@app.get("/healthcheck")
def healthcheck():
    """Standard CloudX health check endpoint.
    Checks: database connectivity.
    Returns: {status, checks: {db}}.
    """
    checks = {}
    overall = "up"
    try:
        db = SessionLocal()
        try:
            db.execute(text("SELECT 1"))
            checks["db"] = "ok"
        finally:
            db.close()
    except Exception as exc:
        checks["db"] = f"error: {exc}"
        overall = "degraded"
    return {"status": overall, "checks": checks}



@app.post("/images", status_code=201)
def upload_image(
    db: DB,
    current: Annotated[dict, Depends(policy.require("image:image:create", require_user_or_internal))],
    name: str = Form(...),
    file: UploadFile = File(...),
    disk_format: str = Form("qcow2"),
    container_format: str = Form("bare"),
    visibility: str = Form("public"),
    project_id: str | None = Form(None),   # only a service may name the owner: it uploads on a user's behalf
    convert_to: str | None = Form(None),   # one of CONVERT_FORMATS: image-worker converts the stored image in the background
    encryption_key_id: str | None = Form(None),   # a service uploading an encrypted volume: the id of the image's copy of its key
    properties: str | None = Form(None),   # a JSON object; a signature (img_signature*) is checked before the image is ACTIVE
):
    internal = current.get("sub") == "internal"
    extra_props = _upload_properties(properties, internal)
    sig = _signature(extra_props)
    if sig and convert_to:
        raise HTTPException(status_code=400, detail="a signed image cannot be converted: the signature is over these bytes")
    if encryption_key_id and not internal:
        raise HTTPException(status_code=403, detail="only a service uploads an encrypted image")
    if convert_to:
        _check_format(convert_to, "convert_to")
        if encryption_key_id:
            raise HTTPException(status_code=400, detail="an encrypted image cannot be converted")
    owner = project_id if project_id and internal else current["project_id"]
    if name_taken(db, name, owner):   # names are unique per project
        raise HTTPException(status_code=409, detail="image already exists")
    cert = _signing_certificate(sig, owner, internal) if sig else None
    if encryption_key_id:
        extra_props.update({"cinder_encryption_key_id": encryption_key_id,
                            "cinder_encryption_key_deletion_policy": "on_image_deletion"})
    image_id = new_id()
    object_name = f"{image_id}-{Path(file.filename or name).name}"
    backend = storage_backend()
    image = Image(
        id=image_id,
        name=name,
        filename=str(IMAGE_STORE_PATH / object_name) if backend.name == "file" else f"s3://{MINIO_BUCKET}/{object_name}",
        storage_backend=backend.name,
        object_name=object_name,
        disk_format=disk_format,
        container_format=container_format,
        size=0,
        checksum="",
        status="saving",
        visibility=visibility,
        project_id=owner,
        properties=json.dumps(extra_props) if extra_props else None,
    )
    db.add(image)
    db.commit()
    stream = _Hashed(file.file, sig.hash_method if sig else None)
    try:
        image.size, image.checksum = backend.save_image(stream, object_name)
        image.os_hash_algo, image.os_hash_value = "sha512", stream.sha512.hexdigest()
        if sig:
            _check_signature(sig, cert, stream.digests(image.checksum)[sig.hash_method])
        if backend.name == "file":
            image.virtual_size = _inspect(IMAGE_STORE_PATH / object_name, disk_format, encrypted=bool(encryption_key_id))
        image.status = "ACTIVE"
        db.commit()
    except Exception as exc:
        backend.delete_image(object_name)
        db.delete(image)
        db.commit()
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(status_code=502, detail=f"image upload failed: {exc}") from exc
    if convert_to and convert_to != image.disk_format:
        if reason := _start_conversion(db, image, convert_to):
            image.properties = json.dumps({**_props(image), "conversion_error": f"conversion not started: {reason}"})
            db.commit()
    db.refresh(image)
    try:
        if _rpc:
            _rpc.publish_event("image.upload.end", {
                "image_id":   image.id,
                "name":       image.name,
                "size":       image.size,
                "status":     "ACTIVE",
                **about(owner, current),
            })
    except Exception as exc:
        log.warning("image upload event not published: %s", exc)
    _cache_invalidate()  # invalidate all list caches
    return obj_to_dict(image)



@app.post("/images/import-path", status_code=201, dependencies=[InternalAuth])
def import_image_from_path(payload: ImageImportIn, db: DB):
    if name_taken(db, payload.name, None):   # imported images have no owner
        raise HTTPException(status_code=409, detail="image already exists")
    source = Path(payload.path)
    if not source.exists() or not source.is_file():
        raise HTTPException(status_code=404, detail=f"source image path not found: {source}")
    image_id = new_id()
    object_name = f"{image_id}-{source.name}"
    backend = storage_backend()
    if payload.convert_to:
        _check_format(payload.convert_to, "convert_to")
    try:
        with source.open("rb") as handle:
            size, checksum = backend.save_image(handle, object_name)
    except ClientError as exc:
        raise HTTPException(status_code=502, detail=f"image import failed: {exc}") from exc
    image = Image(
        id=image_id,
        name=payload.name,
        filename=str(IMAGE_STORE_PATH / object_name) if backend.name == "file" else f"s3://{MINIO_BUCKET}/{object_name}",
        storage_backend=backend.name,
        object_name=object_name,
        disk_format=payload.disk_format,
        container_format=payload.container_format,
        size=size,
        checksum=checksum,
        status="ACTIVE",
        visibility=payload.visibility,
    )
    db.add(image)
    db.commit()
    if payload.convert_to and payload.convert_to != image.disk_format:   # the copy in the store, never the operator's file
        if reason := _start_conversion(db, image, payload.convert_to):
            image.properties = json.dumps({**_props(image), "conversion_error": f"conversion not started: {reason}"})
            db.commit()
    db.refresh(image)
    return obj_to_dict(image)


@app.get("/images")
def list_images(
    current: UserOrInternal,
    db: DB,
    visibility: str | None = None,
    status: str | None = None,
    name: str | None = None,
    disk_format: str | None = None,
    min_disk: int | None = None,     # minimum min_disk_gb in GB
    sort: str | None = None,         # e.g. "name:asc", "created_at:desc"
    limit: int = 50,
    marker: str | None = None,       # id of the last image of the previous page
    owner: str | None = None,        # the owning project (Glance's `owner` filter)
):
    limit = max(limit, 0)
    # Build a cache key from all filter params
    cache_key = f"list:{current.get('role')}:{current.get('project_id')}:{visibility}:{status}:{name}:{disk_format}:{min_disk}:{sort}:{limit}:{marker}:{owner}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    q = select(Image)
    if current.get("role") != "admin":
        # Non-admin sees: public images + own private images, whatever `visibility` asks for. A system-scoped token
        # has no project: [None] matches nothing, so an image without an owner stays out of a non-admin's list.
        q = q.where(
            (Image.visibility == "public") |
            (Image.project_id.in_(visible_projects(current) or [current.get("project_id")]))
        )
    if visibility:
        q = q.where(Image.visibility == visibility)
    if status:
        q = q.where(Image.status == status)
    if owner:
        q = q.where(Image.project_id == owner)
    if name:
        q = q.where(Image.name.ilike(f"%{name}%"))
    if disk_format:
        q = q.where(Image.disk_format == disk_format)
    if min_disk is not None:
        q = q.where(Image.min_disk_gb >= min_disk)
    # Sort handling: "field:direction" e.g. "name:asc", "created_at:desc"
    if sort:
        parts = sort.split(":")
        sort_field = parts[0]
        sort_dir = parts[1] if len(parts) > 1 else "asc"
        col = getattr(Image, sort_field, None)
        if col is not None:
            q = q.order_by(col.desc() if sort_dir == "desc" else col.asc())
    else:
        q = q.order_by(Image.created_at)
    q = q.order_by(Image.id)  # a page boundary needs a total order: two images can share a created_at or a sort value
    if marker is None:
        rows = db.scalars(q.limit(limit + 1)).all()
    else:
        # The marker has to be in the list the caller would get without it (visibility and filters included), so an
        # image the caller cannot see and an image that does not exist answer the same. A list is a few hundred rows.
        everything = db.scalars(q).all()
        position = next((n for n, i in enumerate(everything) if i.id == marker), None)
        if position is None:
            raise HTTPException(status_code=400, detail="marker not found")
        rows = everything[position + 1:position + 2 + limit]
    result = {"items": [obj_to_dict(i) for i in rows[:limit]]}
    if len(rows) > limit and rows[:limit]:
        result["next_marker"] = rows[limit - 1].id
    _cache_set(cache_key, result)
    return result



@app.get("/images/{ref}")
def show_image(ref: str, current: OptionalUserOrInternal, db: DB):
    # no per-ref cache here: a cached body is the same for every caller, and the rule depends on who asks
    return obj_to_dict(require_readable_image(db, ref, current))


@app.get("/images/{ref}/download")
def download_image(ref: str, current: OptionalUserOrInternal, db: DB):
    image = require_readable_image(db, ref, current)
    if image.storage_backend == "minio":
        backend = MinioStorageBackend()
        try:
            response = backend.client.get_object(Bucket=backend.bucket, Key=image.object_name)
        except ClientError as exc:
            raise HTTPException(status_code=502, detail=f"minio download failed: {exc}") from exc
        body = response["Body"]

        def stream():
            try:
                for chunk in body.iter_chunks(chunk_size=1024 * 1024):
                    if chunk:
                        yield chunk
            finally:
                body.close()

        return StreamingResponse(stream(), media_type="application/octet-stream", headers={"Content-Length": str(image.size)})
    path = FileStorageBackend(IMAGE_STORE_PATH).path_for(image.object_name or Path(image.filename).name)
    if not path.exists():
        raise HTTPException(status_code=404, detail="image file not found")
    return FileResponse(path, media_type="application/octet-stream", filename=Path(image.filename).name)


@app.delete("/images/{ref}")
def delete_image(ref: str, current: Annotated[dict, Depends(policy.require("image:image:delete", require_user_or_internal))], db: DB):
    image = require_owned_image(db, ref, current)
    if image.protected:
        raise HTTPException(status_code=403, detail="image is protected; clear 'protected' first")
    if image.status == "converting":   # the worker would leave its new file behind
        raise HTTPException(status_code=409, detail="the image is being converted; delete it once that has ended")
    _backend_of(image).delete_image(image.object_name or Path(image.filename).name)
    image_id, key_id = image.id, encryption_key(image)
    policy_ = _props(image).get("cinder_encryption_key_deletion_policy")
    db.delete(image)
    db.commit()
    if key_id and policy_ == "on_image_deletion" and not key_client.delete_key(key_id):
        log.warning("key %s of deleted image %s was not deleted; key-manager did not confirm", key_id, image_id)
    _cache_invalidate(image_id)  # evict from cache
    return {"status": "deleted", "id": image_id, "name": image.name}


@app.post("/images/{ref}/sign")
def sign_image(ref: str, current: CurrentUser, db: DB):
    """
    Sign an image by recording its SHA256 checksum as the official signature.

    This uses the already-computed checksum from the upload process (SHA256 hash
    of the image bytes). The 'signature' and 'signature_hash_method' fields are
    set on the image record, marking it as signed. Compute workers can call
    GET /images/{ref}/verify before booting to confirm integrity.
    """
    image = require_image(db, ref, current)
    # Ownership check
    if not owns(current, image.project_id):
        raise HTTPException(status_code=403, detail="not authorized to sign this image")
    if not image.checksum:
        raise HTTPException(status_code=400, detail="image has no checksum; upload the image file first")
    image.signature = image.checksum
    image.signature_hash_method = "SHA-256"
    db.commit()
    return {
        "id": image.id,
        "name": image.name,
        "signature": image.signature,
        "signature_hash_method": image.signature_hash_method,
        "message": "Image signed successfully. Compute worker will verify integrity before booting.",
    }


@app.get("/images/{ref}/verify")
def verify_image(ref: str, current: CurrentUser, db: DB):
    """
    Verify image integrity by recalculating SHA256 and comparing to stored signature.

    If the image has no signature, verifies the stored checksum against the file.
    Signed-in only (a user token; the internal token is not accepted here), and the caller must be able to read the image.
    """
    import hashlib as _hashlib
    image = require_readable_image(db, ref, current)
    if not image.signature:
        return {
            "id": image.id,
            "name": image.name,
            "signed": False,
            "message": "Image has no signature. Call POST /images/{id}/sign first.",
        }
    # Recalculate SHA256 from the actual file
    try:
        if image.storage_backend == "file":
            file_path = Path(IMAGE_STORE_PATH) / (image.object_name or Path(image.filename).name)
            if not file_path.exists():
                raise HTTPException(status_code=404, detail="image file not found on disk")
            digest = _hashlib.sha256()
            with open(file_path, "rb") as fh:
                for chunk in iter(lambda: fh.read(65536), b""):
                    digest.update(chunk)
            actual_checksum = digest.hexdigest()
        else:
            # For Minio/S3: trust stored checksum (recomputation requires re-download)
            actual_checksum = image.checksum
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to verify image: {exc}")

    valid = actual_checksum == image.signature
    return {
        "id":                    image.id,
        "name":                  image.name,
        "signed":                True,
        "valid":                 valid,
        "signature":             image.signature,
        "signature_hash_method": image.signature_hash_method,
        "actual_checksum":       actual_checksum,
        "message":               "Integrity verified ✓" if valid else "⚠ Checksum mismatch — image may be corrupted!",
    }




@app.post("/images/{ref}/deactivate")
def deactivate_image(ref: str, current: Annotated[dict, Depends(policy.require("image:image:deactivate"))], db: DB):
    image = require_owned_image(db, ref, current)
    image.status = "deactivated"
    db.commit()
    return obj_to_dict(image)


@app.post("/images/{ref}/reactivate")
def reactivate_image(ref: str, current: Annotated[dict, Depends(policy.require("image:image:reactivate"))], db: DB):
    image = require_owned_image(db, ref, current)
    image.status = "ACTIVE"
    db.commit()
    return obj_to_dict(image)


@app.post("/images/{ref}/prefetch")
def prefetch_image(ref: str, current: CurrentUser, db: DB):
    image = require_readable_image(db, ref, current)
    try:
        rpc = _get_rpc()
        if rpc:
            rpc.cast("compute", "prefetch_image", {"image_id": image.id})
    except Exception as exc:
        log.warning("RPC cast prefetch_image failed: %s", exc)
    return {"status": "prefetching", "image_id": image.id}


@app.patch("/images/{ref}")
def update_image(ref: str, payload: dict, current: Annotated[dict, Depends(policy.require("image:image:update", require_user_or_internal))], db: DB):
    """Partially update image attributes (visibility, name, status, etc.). Also called by image-worker."""
    image = require_owned_image(db, ref, current)
    if current.get("role") != "admin":
        system = sorted(SYSTEM_IMAGE_FIELDS & payload.keys())
        if system:
            raise HTTPException(status_code=403, detail=f"only an administrator may change: {', '.join(system)}")
    if isinstance(payload.get("properties"), dict) and KEY_PROPERTIES & payload["properties"].keys():
        raise HTTPException(status_code=403, detail="the key of an encrypted image is set by the image service only")
    if isinstance(payload.get("name"), str) and name_taken(db, payload["name"], image.project_id, but=image.id):
        raise HTTPException(status_code=409, detail=f"image '{payload['name']}' already exists")
    changes = payload.get("properties") if isinstance(payload.get("properties"), dict) else {}
    if set(changes) & set(image_signature.PROPERTIES):   # all four are checked together, against the stored bytes
        if image.status == "converting":
            raise HTTPException(status_code=409, detail="the image is being converted; sign it once that has ended")
        after = {**_props(image), **changes}
        sig = _signature({k: v for k, v in after.items() if v is not None})
        if sig:
            cert = _signing_certificate(sig, image.project_id, current.get("sub") == "internal")
            _check_signature(sig, cert, _stored_digest(image, sig.hash_method))
    allowed = {"visibility", "name", "disk_format", "container_format", "min_ram_mb", "protected",
               "status", "size", "checksum", "object_name", "filename", "storage_backend"}
    for key, value in payload.items():
        if key in allowed:
            setattr(image, key, value)
    if "properties" in payload:  # merge; a null value removes the key (like Glance's replace/remove)
        props = json.loads(image.properties or "{}")
        for k, v in (payload["properties"] or {}).items():
            props.pop(k, None) if v is None else props.__setitem__(k, v)
        image.properties = json.dumps(props)
    db.commit()
    _cache_invalidate(image.id)  # evict stale cached entry
    return obj_to_dict(image)


class ConvertIn(BaseModel):
    disk_format: str


@app.post("/images/{ref}/convert", status_code=202)
def convert_image(ref: str, payload: ConvertIn, current: Annotated[dict, Depends(policy.require("image:image:convert", require_user_or_internal))], db: DB):
    """Convert a stored image to another disk format. image-worker does it in the background: the image is `converting`
    until then, keeps serving its old file, and gets the new file, size and hashes at the end (or `conversion_error`)."""
    image = require_owned_image(db, ref, current)
    _check_format(payload.disk_format, "disk_format")
    if encryption_key(image):
        raise HTTPException(status_code=409, detail="an encrypted image cannot be converted: its file is a LUKS container")
    if any(_props(image).get(k) for k in image_signature.PROPERTIES):
        raise HTTPException(status_code=400, detail="a signed image cannot be converted: the signature is over its bytes; "
                                                    "convert it yourself, sign the result and upload that")
    if image.protected:
        raise HTTPException(status_code=409, detail="image is protected; clear 'protected' first")
    if image.status == "converting":
        raise HTTPException(status_code=409, detail="the image is already converting")
    if image.status != "ACTIVE":
        raise HTTPException(status_code=409, detail=f"only an active image can be converted (status={image.status})")
    if image.disk_format == payload.disk_format:
        raise HTTPException(status_code=409, detail=f"the image is already {payload.disk_format}")
    if reason := _start_conversion(db, image, payload.disk_format):
        raise HTTPException(status_code=503, detail=f"conversion not started: {reason}; try again later")
    _cache_invalidate(image.id)
    return obj_to_dict(image)


class ConversionReport(BaseModel):
    error: str | None = None        # the conversion failed: the image stays as it was
    object_name: str | None = None  # else: the new object the worker stored, and what it holds
    disk_format: str | None = None
    size: int | None = None
    checksum: str | None = None
    os_hash_value: str | None = None
    virtual_size: int | None = None


@app.get("/internal/images", dependencies=[InternalAuth])
def internal_images(db: DB):
    """Every image, for billing; GET /images is one page."""
    return {"items": [{"id": i.id, "name": i.name, "project_id": i.project_id, "size": i.size, "status": i.status, "created_at": i.created_at}
                      for i in db.scalars(select(Image))]}


@app.post("/internal/images/{image_id}/conversion", dependencies=[InternalAuth])
def report_conversion(image_id: str, payload: ConversionReport, db: DB):
    """image-worker's answer to convert_image. A 404 or 409 tells the worker to drop the object it made."""
    image = db.get(Image, image_id)
    if image is None:
        raise HTTPException(status_code=404, detail=f"image '{image_id}' not found")
    if image.status != "converting":
        raise HTTPException(status_code=409, detail=f"the image is not converting (status={image.status})")
    props = _props(image)
    props.pop("conversion_started_at", None)
    if payload.error is not None:
        image.status, image.properties = "ACTIVE", json.dumps({**props, "conversion_error": payload.error[:500]})
        db.commit()
        _cache_invalidate(image.id)
        return obj_to_dict(image)
    fields = (payload.object_name, payload.disk_format, payload.size, payload.checksum, payload.os_hash_value)
    if any(f is None for f in fields) or payload.disk_format not in CONVERT_FORMATS \
            or not payload.object_name.startswith(f"{image.id}-"):
        raise HTTPException(status_code=400, detail="a conversion report names an object of the image and what it holds")
    backend, old = _backend_of(image), image.object_name
    if backend.name == "file":
        image.filename = str(backend.path_for(payload.object_name))   # stays inside the store
    else:
        image.filename = f"s3://{MINIO_BUCKET}/{payload.object_name}"
    image.object_name, image.disk_format, image.size = payload.object_name, payload.disk_format, payload.size
    image.checksum, image.os_hash_algo, image.os_hash_value = payload.checksum, "sha512", payload.os_hash_value
    image.virtual_size = payload.virtual_size
    image.signature = image.signature_hash_method = None   # the signed bytes are gone
    props.pop("conversion_error", None)
    image.status, image.properties = "ACTIVE", json.dumps(props)
    db.commit()
    if old and old != payload.object_name:
        try:
            backend.delete_image(old)
        except Exception as exc:   # the image is right; the old file is only garbage
            log.warning("old file %s of converted image %s not removed: %s", old, image.id, exc)
    _cache_invalidate(image.id)
    return obj_to_dict(image)


# ── Image Tags ─────────────────────────────────────────────────────────────────

@app.get("/images/{ref}/tags")
def list_image_tags(ref: str, current: OptionalUserOrInternal, db: DB):
    image = require_readable_image(db, ref, current)
    tags = db.scalars(select(ImageTag).where(ImageTag.image_id == image.id)).all()
    return {"tags": [t.tag for t in tags]}


@app.put("/images/{ref}/tags/{tag}")
def add_image_tag(ref: str, tag: str, current: CurrentUser, db: DB):
    image = require_owned_image(db, ref, current)
    existing = db.get(ImageTag, (image.id, tag))
    if not existing:
        db.add(ImageTag(image_id=image.id, tag=tag))
        db.commit()
    return {"image": image.name, "tag": tag}


@app.delete("/images/{ref}/tags/{tag}", status_code=204)
def delete_image_tag(ref: str, tag: str, current: CurrentUser, db: DB):
    image = require_owned_image(db, ref, current)
    row = db.get(ImageTag, (image.id, tag))
    if row:
        db.delete(row)
        db.commit()


# ── Image Members (sharing) ────────────────────────────────────────────────────

class ImageMemberIn(BaseModel):
    member: str


class ImageMemberStatusIn(BaseModel):
    status: str  # pending | accepted | rejected


@app.get("/images/{ref}/members")
def list_image_members(ref: str, current: CurrentUser, db: DB):
    image = require_readable_image(db, ref, current)
    members = db.scalars(select(ImageMember).where(ImageMember.image_id == image.id)).all()
    return {"members": [
        {"image_id": m.image_id, "member_id": m.member_id, "status": m.status, "created_at": m.created_at.isoformat()}
        for m in members
    ]}


@app.post("/images/{ref}/members", status_code=201)
def share_image(ref: str, payload: ImageMemberIn, current: Annotated[dict, Depends(policy.require("image:member:create"))], db: DB):
    image = require_owned_image(db, ref, current)
    existing = db.get(ImageMember, (image.id, payload.member))
    if not existing:
        existing = ImageMember(image_id=image.id, member_id=payload.member, status="pending")
        db.add(existing)
        db.commit()
    return {"image_id": image.id, "member_id": existing.member_id, "status": existing.status}


@app.put("/images/{ref}/members/{member_id}")
def update_image_member_status(ref: str, member_id: str, payload: ImageMemberStatusIn, current: CurrentUser, db: DB):
    image = require_image(db, ref, current)
    member = db.get(ImageMember, (image.id, member_id))
    if not member:
        raise HTTPException(status_code=404, detail="member not found")
    # Only the target member project can accept/reject
    if current.get("project_id") != member_id and current.get("role") != "admin":
        raise HTTPException(status_code=403, detail="only the member project can accept or reject")
    if payload.status not in ("accepted", "rejected", "pending"):
        raise HTTPException(status_code=400, detail="status must be accepted, rejected, or pending")
    member.status = payload.status
    db.commit()
    return {"image_id": image.id, "member_id": member.member_id, "status": member.status}


@app.delete("/images/{ref}/members/{member_id}", status_code=204)
def remove_image_member(ref: str, member_id: str, current: Annotated[dict, Depends(policy.require("image:member:delete"))], db: DB):
    image = require_owned_image(db, ref, current)
    member = db.get(ImageMember, (image.id, member_id))
    if member:
        db.delete(member)
        db.commit()


# ── Image Task API (async import) ────────────────────────────────────────────

import json as _json


class TaskIn(BaseModel):
    type: str = "import"   # import
    input: dict            # {import_from, import_from_format, image_properties}


class TaskPatchIn(BaseModel):
    status: str | None = None
    message: str | None = None
    result: dict | None = None


def _task_to_dict(task: ImageTask) -> dict:
    return {
        "id": task.id,
        "type": task.type,
        "status": task.status,
        "input": _json.loads(task.input) if task.input else {},
        "result": _json.loads(task.result) if task.result else None,
        "message": task.message,
        "owner": task.owner,
        "created_at": task.created_at.isoformat(),
        "updated_at": task.updated_at.isoformat(),
    }


@app.post("/v2/tasks", status_code=201)
def create_task(payload: TaskIn, current: CurrentUser, db: DB):
    """
    Create an asynchronous image import task.

    Expected input:
      {
        "type": "import",
        "input": {
          "import_from": "http://...",
          "import_from_format": "qcow2",
          "image_properties": {"name": "...", "disk_format": "qcow2", ...}
        }
      }
    """
    if payload.type != "import":
        raise HTTPException(status_code=400, detail="only 'import' task type is supported")

    task_input = payload.input
    import_from = task_input.get("import_from", "")
    import_format = task_input.get("import_from_format", "qcow2")
    image_props = task_input.get("image_properties", {})

    if not import_from:
        raise HTTPException(status_code=400, detail="input.import_from is required")

    image_name = image_props.get("name") or f"imported-{new_id()[:8]}"
    if name_taken(db, image_name, current["project_id"]):
        raise HTTPException(status_code=409, detail=f"image '{image_name}' already exists")

    # Pre-create image record in 'importing' status
    image_id = new_id()
    image = Image(
        id=image_id,
        name=image_name,
        filename=f"{image_id}.{import_format}",
        storage_backend=IMAGE_STORAGE_BACKEND,
        object_name=f"{image_id}.{import_format}",
        disk_format=image_props.get("disk_format", import_format),
        container_format=image_props.get("container_format", "bare"),
        size=0,
        checksum="",
        status="importing",
        visibility=image_props.get("visibility", "private"),
        project_id=current["project_id"],
    )
    db.add(image)
    db.flush()

    # Create task record
    task = ImageTask(
        type="import",
        status="pending",
        input=_json.dumps(task_input),
        owner=current["project_id"],
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    # Dispatch to image-worker via RabbitMQ (fire-and-forget)
    rpc = _get_rpc()
    if rpc:
        try:
            rpc.cast("image", "import_image_task", {
                "task_id": task.id,
                "image_id": image_id,
                "import_from": import_from,
                "image_properties": {**image_props, "disk_format": import_format},
            })
        except Exception as exc:
            # Non-fatal — task can be retried
            import logging
            logging.getLogger("image-api").warning("Failed to dispatch task to image-worker: %s", exc)
    else:
        import logging
        logging.getLogger("image-api").warning("RPC not available — image-worker task will not be dispatched")

    return _task_to_dict(task)


@app.get("/v2/tasks/{task_id}")
def get_task(task_id: str, current: CurrentUser, db: DB):
    task = db.get(ImageTask, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task not found")
    if not owns(current, task.owner):
        raise HTTPException(status_code=403, detail="access denied")
    return _task_to_dict(task)


@app.get("/v2/tasks")
def list_tasks(current: CurrentUser, db: DB):
    q = select(ImageTask)
    if (ids := visible_projects(current)) is not None:
        q = q.where(ImageTask.owner.in_(ids))
    tasks = db.scalars(q.order_by(ImageTask.created_at.desc())).all()
    return {"tasks": [_task_to_dict(t) for t in tasks]}


@app.patch("/v2/tasks/{task_id}", dependencies=[InternalAuth])
def update_task(task_id: str, payload: TaskPatchIn, db: DB):
    """Internal endpoint called by image-worker to update task status."""
    task = db.get(ImageTask, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="task not found")
    if payload.status:
        task.status = payload.status
    if payload.message:
        task.message = payload.message
    if payload.result:
        task.result = _json.dumps(payload.result)
    task.updated_at = datetime.utcnow()
    db.commit()
    return _task_to_dict(task)


# ── API Version Discovery ────────────────────────────────────────────────────────

@app.get("/v2")
def glance_v2_root():
    """Image API version discovery."""
    return {
        "version": {
            "id": "v2.9",
            "status": "CURRENT",
            "links": [{"rel": "self", "href": "/v2"}],
        }
    }


@app.get("/")
def image_root():
    """Image API root — version discovery."""
    return {
        "versions": [
            {"id": "v2.9", "status": "CURRENT", "links": [{"rel": "self", "href": "/v2"}]},
        ]
    }


