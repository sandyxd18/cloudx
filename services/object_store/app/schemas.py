"""Request bodies."""
from datetime import datetime

from pydantic import BaseModel, Field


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
    visibility: str = Field(..., pattern="^(private|public-read)$")


class ObjectUpdateIn(BaseModel):
    metadata: dict[str, str] | None = None     # replaces the whole metadata
    content_type: str | None = Field(default=None, min_length=1)
    expires_at: datetime | None = None         # null: the object does not expire
