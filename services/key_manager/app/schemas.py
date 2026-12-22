"""Request and response bodies of key-manager-api."""
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class SecretIn(BaseModel):
    name: str = Field(..., max_length=128)
    secret_type: str = "symmetric"
    payload: str | None = None   # leave out to give it later with PUT /secrets/{id}
    payload_content_type: str | None = Field(None, max_length=64)
    payload_content_encoding: str | None = None   # "base64" for binary
    algorithm: str | None = "aes"
    bit_length: int | None = 256
    mode: str | None = "cbc"
    expiration: datetime | None = None
    metadata: dict[str, str] = Field(default_factory=dict)


class SecretPayloadIn(BaseModel):
    payload: str
    payload_content_type: str | None = Field(None, max_length=64)
    payload_content_encoding: str | None = None


class SecretOut(BaseModel):
    id: str
    name: str
    secret_type: str
    status: str = "ACTIVE"
    payload: str | None = None
    has_payload: bool = False   # the list and a policy that hides the payload leave `payload` empty; this says whether there is one
    payload_content_type: str | None = None
    payload_content_encoding: str | None = None
    algorithm: str | None = None
    bit_length: int | None = None
    mode: str | None = None
    expiration: datetime | None = None
    metadata: dict[str, str] = Field(default_factory=dict)
    creator_id: str | None = None
    project_id: str
    created_at: datetime
    updated_at: datetime


class MetadataValueIn(BaseModel):
    value: str


class MetadataItemIn(BaseModel):
    key: str
    value: str


class MetadataIn(BaseModel):
    metadata: dict[str, str]


class SecretRef(BaseModel):
    name: str | None = Field(None, max_length=64)
    secret_id: str


class ContainerIn(BaseModel):
    name: str = Field(..., max_length=128)
    container_type: str = "generic"
    secret_refs: list[str | SecretRef] = Field(default_factory=list)   # ids (generic only) or {"name", "secret_id"}


class ContainerOut(BaseModel):
    id: str
    name: str
    container_type: str
    secret_refs: list[str | SecretRef]
    creator_id: str | None = None
    project_id: str
    created_at: datetime
    updated_at: datetime


class OrderIn(BaseModel):
    type: str
    meta: dict = Field(default_factory=dict)


class OrderOut(BaseModel):
    id: str
    type: str
    status: str
    meta: dict
    secret_ref: str | None = None
    container_ref: str | None = None
    project_id: str
    creator_id: str | None = None
    created_at: datetime
    updated_at: datetime


def _user_ids(values: list[str]) -> list[str]:
    cleaned = []
    for value in values:
        value = value.strip()
        if not value or len(value) > 64:
            raise ValueError("a user id is 1 to 64 characters")
        if value not in cleaned:
            cleaned.append(value)
    return cleaned


class AclRead(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    users: list[str] = Field(default_factory=list, max_length=100)
    project_access: bool = Field(True, alias="project-access", strict=True)

    _users = field_validator("users")(_user_ids)


class AclIn(BaseModel):
    """PUT: the whole read ACL, replaced."""
    model_config = ConfigDict(extra="forbid")
    read: AclRead


class AclReadPatch(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    users: list[str] | None = Field(None, max_length=100)
    project_access: bool | None = Field(None, alias="project-access", strict=True)

    @field_validator("users")
    @classmethod
    def _users(cls, values):
        return None if values is None else _user_ids(values)


class AclPatchIn(BaseModel):
    """POST: only what is named changes."""
    model_config = ConfigDict(extra="forbid")
    read: AclReadPatch


class AclOut(BaseModel):
    read: AclRead


class ConsumerIn(BaseModel):
    service: str = Field(..., min_length=1, max_length=64)
    resource_type: str = Field(..., min_length=1, max_length=64)
    resource_id: str = Field(..., min_length=1, max_length=128)
    resource_url: str | None = Field(None, max_length=512)


class ConsumerKey(BaseModel):
    service: str = Field(..., min_length=1, max_length=64)
    resource_type: str = Field(..., min_length=1, max_length=64)
    resource_id: str = Field(..., min_length=1, max_length=128)


class ConsumerOut(BaseModel):
    id: str
    service: str
    resource_type: str
    resource_id: str
    resource_url: str | None = None
    creator_id: str | None = None
    created_at: datetime
