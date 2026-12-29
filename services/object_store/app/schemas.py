"""Request bodies."""
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .signing import MAX_SECONDS


class BucketTypeIn(BaseModel):
    name: str
    driver: str = Field(..., pattern="^(s3|filesystem)$")
    config: dict = Field(default_factory=dict)
    description: str | None = None
    is_default: bool = False


class BucketTypeUpdate(BaseModel):
    config: dict | None = None        # merged into the present one; null removes a setting
    description: str | None = None
    is_default: bool | None = None


class BucketIn(BaseModel):
    name: str = Field(..., pattern=r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")  # no '.', '/', '..'
    bucket_type_id: str | None = None                                     # id or name
    visibility: str = Field(default="private", pattern="^(private|public-read)$")


class BucketUpdateIn(BaseModel):
    visibility: str | None = Field(default=None, pattern="^(private|public-read)$")
    versioning: str | None = Field(default=None, pattern="^(enabled|suspended)$")
    max_bytes: int | None = Field(default=None, ge=0, le=2 ** 63 - 1)      # null: no limit
    max_objects: int | None = Field(default=None, ge=0, le=2 ** 31 - 1)

    @model_validator(mode="after")
    def _something(self):
        if self.visibility is None and self.versioning is None and not self.model_fields_set & {"max_bytes", "max_objects"}:
            raise ValueError("nothing to change")
        return self


Id = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]


class Grantees(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projects: list[Id] = Field(default_factory=list, max_length=100)   # ids
    users: list[Id] = Field(default_factory=list, max_length=100)


class AclIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    read: Grantees = Field(default_factory=Grantees)
    write: Grantees = Field(default_factory=Grantees)


class SignIn(BaseModel):
    key: str
    method: Literal["GET", "PUT"] = "GET"
    expires_in: int = Field(default=3600, ge=1, le=MAX_SECONDS)   # seconds


class KeysIn(BaseModel):
    keys: list[str] = Field(min_length=1, max_length=1000)


class SignManyIn(KeysIn):
    method: Literal["GET", "PUT"] = "GET"
    expires_in: int = Field(default=3600, ge=1, le=MAX_SECONDS)


class LifecycleRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prefix: str = Field(default="", max_length=1024)
    expire_days: int | None = Field(default=None, ge=1, le=36500)         # delete objects
    old_version_days: int | None = Field(default=None, ge=1, le=36500)    # delete old versions for good
    abort_upload_days: int | None = Field(default=None, ge=1, le=36500)   # drop uploads that are not completed

    @model_validator(mode="after")
    def _something(self):
        if self.expire_days is self.old_version_days is self.abort_upload_days is None:
            raise ValueError("a rule needs expire_days, old_version_days or abort_upload_days")
        return self


class LifecycleIn(BaseModel):
    rules: list[LifecycleRule] = Field(..., max_length=100)


class UploadIn(BaseModel):
    key: str
    content_type: str = "application/octet-stream"
    metadata: dict[str, str] = Field(default_factory=dict)
    expires_at: datetime | None = None


class PartRef(BaseModel):
    number: int
    etag: str | None = None


class CompleteIn(BaseModel):
    parts: list[PartRef] | None = None   # without it: all that were uploaded


class ObjectUpdateIn(BaseModel):
    metadata: dict[str, str] | None = None     # replaces the whole metadata
    content_type: str | None = Field(default=None, min_length=1)
    expires_at: datetime | None = None         # null: the object does not expire
