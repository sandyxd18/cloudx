"""Tables of object-store."""
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, false
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Keys are listed and compared in byte order, whatever the locale of the database (sqlite does so by itself).
Key = String().with_variant(postgresql.VARCHAR(collation="C"), "postgresql")


class Base(DeclarativeBase):
    pass


def new_id() -> str:
    return str(uuid.uuid4())


def now() -> datetime:
    return datetime.utcnow()


class BucketType(Base):
    __tablename__ = "object_store_bucket_types"

    id:           Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    name:         Mapped[str] = mapped_column(String, unique=True, index=True)
    driver:       Mapped[str] = mapped_column(String)  # s3 | filesystem
    config:       Mapped[str] = mapped_column(String, default="{}")  # JSON
    description:  Mapped[str | None] = mapped_column(String, nullable=True)
    is_default:   Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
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
    size_bytes:      Mapped[int] = mapped_column(BigInteger, default=0)
    object_count:    Mapped[int] = mapped_column(Integer, default=0)
    created_at:      Mapped[datetime] = mapped_column(DateTime, default=now)

    @property
    def backend(self) -> str:
        """The bucket's name in the storage backend."""
        return self.backend_name or self.name


class ObjectMeta(Base):
    __tablename__ = "object_store_objects"
    __table_args__ = (Index("uq_object_store_objects_bucket_key", "bucket_id", "key", unique=True),)

    id:           Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    bucket_id:    Mapped[str] = mapped_column(String, ForeignKey("object_store_buckets.id", ondelete="CASCADE"))
    key:          Mapped[str] = mapped_column(Key, index=True)
    backend_key:  Mapped[str | None] = mapped_column(String, nullable=True)  # None: stored before 2.0, the backend has it as `key`
    size:         Mapped[int] = mapped_column(BigInteger, default=0)
    content_type: Mapped[str] = mapped_column(String, default="application/octet-stream")
    etag:         Mapped[str | None] = mapped_column(String, nullable=True)  # MD5 of the content; None: stored before 2.0
    meta_json:    Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at:   Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    created_at:   Mapped[datetime] = mapped_column(DateTime, default=now)  # when this content was stored


class Garbage(Base):
    """What the backend must no longer hold: content that was replaced or deleted, and (before it is uploaded) every new content, so
    that an upload which never finishes is found again. Written in the transaction that lets go of the content; the sweeper deletes."""
    __tablename__ = "object_store_garbage"

    id:             Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bucket_type_id: Mapped[str] = mapped_column(String, ForeignKey("object_store_bucket_types.id"), index=True)
    backend_bucket: Mapped[str] = mapped_column(String, index=True)
    backend_key:    Mapped[str | None] = mapped_column(String, nullable=True)  # None: the backend bucket itself
    pending:        Mapped[bool] = mapped_column(Boolean, default=False)        # an upload that is still going on
    not_before:     Mapped[datetime] = mapped_column(DateTime, index=True)
    attempts:       Mapped[int] = mapped_column(Integer, default=0)
    last_error:     Mapped[str | None] = mapped_column(Text, nullable=True)
