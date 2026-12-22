"""Request and response bodies of key-manager-api."""
from datetime import datetime

from pydantic import BaseModel, Field


class SecretIn(BaseModel):
    name: str = Field(..., max_length=128)
    secret_type: str = "symmetric"
    payload: str
    algorithm: str | None = "aes"
    bit_length: int | None = 256
    mode: str | None = "cbc"


class SecretOut(BaseModel):
    id: str
    name: str
    secret_type: str
    payload: str | None = None
    algorithm: str | None = None
    bit_length: int | None = None
    mode: str | None = None
    project_id: str
    created_at: datetime
    updated_at: datetime


class ContainerIn(BaseModel):
    name: str = Field(..., max_length=128)
    container_type: str = "generic"
    secret_refs: list[str] = Field(default_factory=list)


class ContainerOut(BaseModel):
    id: str
    name: str
    container_type: str
    secret_refs: list[str]
    project_id: str
    created_at: datetime
    updated_at: datetime
