"""Tables of object-store."""
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, false, text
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
    size_bytes:      Mapped[int] = mapped_column(BigInteger, default=0)      # of its objects
    object_count:    Mapped[int] = mapped_column(Integer, default=0)
    other_bytes:     Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"))   # of old versions and of uploads that are not completed
    versioning:      Mapped[str] = mapped_column(String, default="off", server_default="off")       # off | enabled | suspended
    lifecycle_json:  Mapped[str | None] = mapped_column(Text, nullable=True)           # list of rules
    lifecycle_at:    Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # when the rules were last carried out
    max_bytes:       Mapped[int | None] = mapped_column(BigInteger, nullable=True)     # of size_bytes + other_bytes; None: no limit
    max_objects:     Mapped[int | None] = mapped_column(Integer, nullable=True)        # of object_count
    signing_key:     Mapped[str | None] = mapped_column(String, nullable=True)         # of its signed URLs; None: there are none
    created_at:      Mapped[datetime] = mapped_column(DateTime, default=now)

    @property
    def backend(self) -> str:
        """The bucket's name in the storage backend."""
        return self.backend_name or self.name


class Grant(Base):
    """What a project or user that the bucket does not belong to may do with its objects."""
    __tablename__ = "object_store_grants"

    bucket_id:    Mapped[str] = mapped_column(String, ForeignKey("object_store_buckets.id", ondelete="CASCADE"), primary_key=True)
    permission:   Mapped[str] = mapped_column(String, primary_key=True)   # read | write
    kind:         Mapped[str] = mapped_column(String, primary_key=True)   # project | user
    grantee:      Mapped[str] = mapped_column(String, primary_key=True, index=True)


class Content:
    """What an object and an old version have in common."""
    backend_key:  Mapped[str | None] = mapped_column(String, nullable=True)  # None: stored before 2.0, the backend has it as `key`
    part_count:   Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))  # over 0: the content is in that many Part rows, and `backend_key` names nothing
    size:         Mapped[int] = mapped_column(BigInteger, default=0)
    content_type: Mapped[str] = mapped_column(String, default="application/octet-stream")
    etag:         Mapped[str | None] = mapped_column(String, nullable=True)  # MD5 of the content (of parts: see storage.complete_upload); None: stored before 2.0
    meta_json:    Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at:   Mapped[datetime] = mapped_column(DateTime, default=now)    # when this content was stored


CONTENT = ("backend_key", "part_count", "size", "content_type", "etag", "meta_json", "created_at")


class ObjectMeta(Content, Base):
    """The objects as everybody sees them: one row per key."""
    __tablename__ = "object_store_objects"
    __table_args__ = (Index("uq_object_store_objects_bucket_key", "bucket_id", "key", unique=True),)

    id:           Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    bucket_id:    Mapped[str] = mapped_column(String, ForeignKey("object_store_buckets.id", ondelete="CASCADE"))
    key:          Mapped[str] = mapped_column(Key, index=True)
    version_id:   Mapped[str | None] = mapped_column(String, nullable=True)  # of the content; None: that of a row without one is its id
    versioned:    Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())  # stored while the bucket kept versions
    expires_at:   Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)

    @property
    def version(self) -> str:
        return self.version_id or self.id


class ObjectVersion(Content, Base):
    """Content that is no longer the object's, or a marker that says the object was deleted. The highest `seq` of a key is the newest."""
    __tablename__ = "object_store_versions"
    __table_args__ = (Index("ix_object_store_versions_bucket_key", "bucket_id", "key", "seq"),)

    seq:          Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    version_id:   Mapped[str] = mapped_column(String, unique=True, default=new_id)
    bucket_id:    Mapped[str] = mapped_column(String, ForeignKey("object_store_buckets.id", ondelete="CASCADE"))
    key:          Mapped[str] = mapped_column(Key)
    is_marker:    Mapped[bool] = mapped_column(Boolean, default=False)
    retired_at:   Mapped[datetime] = mapped_column(DateTime, default=now)

    @property
    def version(self) -> str:
        return self.version_id


class Upload(Base):
    """An object that is being sent in parts. Its id becomes the version id of the object, so its parts need no change then."""
    __tablename__ = "object_store_uploads"

    id:           Mapped[str] = mapped_column(String, primary_key=True, default=new_id)
    bucket_id:    Mapped[str] = mapped_column(String, ForeignKey("object_store_buckets.id", ondelete="CASCADE"), index=True)
    key:          Mapped[str] = mapped_column(Key)
    content_type: Mapped[str] = mapped_column(String)
    meta_json:    Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at:   Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at:   Mapped[datetime] = mapped_column(DateTime, default=now, index=True)


class Part(Base):
    """A part of an upload, of an object or of an old version: whichever has `version_id`."""
    __tablename__ = "object_store_parts"
    __table_args__ = (Index("uq_object_store_parts_version_number", "version_id", "number", unique=True),)

    id:           Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    bucket_id:    Mapped[str] = mapped_column(String, ForeignKey("object_store_buckets.id", ondelete="CASCADE"), index=True)
    version_id:   Mapped[str] = mapped_column(String)
    number:       Mapped[int] = mapped_column(Integer)
    backend_key:  Mapped[str] = mapped_column(String)
    size:         Mapped[int] = mapped_column(BigInteger)
    etag:         Mapped[str] = mapped_column(String)
    created_at:   Mapped[datetime] = mapped_column(DateTime, default=now)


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
