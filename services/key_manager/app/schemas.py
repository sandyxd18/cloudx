"""Request and response bodies of key-manager-api."""
from datetime import datetime

from pydantic import BaseModel, Field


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
