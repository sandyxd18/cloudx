"""What callers send."""
import json
import re
from typing import Annotated, Any

from fastapi import HTTPException
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

MAX_BODY = 64 * 1024
MAX_DEPTH = 100
MAX_TTL = 14 * 86400
IDS_RE = re.compile(r"\d{1,18}(,\d{1,18}){0,19}\Z", re.ASCII)


def _no_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("must not contain a NUL character")
    return value


Text = Annotated[str, AfterValidator(_no_nul)]
Description = Annotated[Text, Field(max_length=255)]
Metadata = Annotated[dict[Annotated[Text, Field(min_length=1, max_length=64)], Annotated[Text, Field(max_length=255)]], Field(max_length=50)]
Ttl = Annotated[int, Field(ge=60, le=MAX_TTL)]
SubscriptionTtl = Annotated[int, Field(ge=60, le=366 * 86400)]
Secret = Annotated[Text, Field(min_length=16, max_length=128, pattern=r"^[\x21-\x7e]+$")]
Delay = Annotated[int, Field(ge=0, le=900)]


class QueueIn(BaseModel):
    """The settings of a queue. In a PATCH only those that are there change."""
    model_config = ConfigDict(extra="forbid")
    description: Description = ""
    metadata: Metadata = {}
    default_ttl: Ttl = 3600
    default_delay: Delay = 0
    max_message_bytes: Annotated[int, Field(ge=1, le=MAX_BODY)] = MAX_BODY
    dead_letter_queue: str | None = None
    max_claims: Annotated[int, Field(ge=1, le=100)] | None = None


class MessageIn(BaseModel):
    body: Any
    ttl: Ttl | None = None
    delay: Delay | None = None


class PostIn(BaseModel):
    messages: list[MessageIn] = Field(min_length=1, max_length=10)


class TopicIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: Description = ""
    metadata: Metadata = {}


class PublishedIn(BaseModel):
    """No ttl or delay: those of each queue apply."""
    model_config = ConfigDict(extra="forbid")
    body: Any


class PublishIn(BaseModel):
    messages: list[PublishedIn] = Field(min_length=1, max_length=10)


class SubscriptionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    queue: str | None = None
    url: Annotated[str, Field(max_length=2048, pattern=r"^[hH][tT][tT][pP][sS]?://[^\s\x00-\x1f\x7f]+$")] | None = None
    secret: Secret | None = None
    dead_letter_queue: str | None = None
    ttl: SubscriptionTtl | None = None

    @model_validator(mode="after")
    def _one_kind(self):
        if (self.queue is None) == (self.url is None):
            raise ValueError("give either queue or url")
        if self.queue is not None and (self.secret is not None or self.dead_letter_queue is not None):
            raise ValueError("secret and dead_letter_queue are for a url; a queue has a dead-letter queue of its own")
        return self


class SubscriptionPatch(BaseModel):
    """Only what is there changes. ttl counts from now; null: the subscription does not end."""
    model_config = ConfigDict(extra="forbid")
    secret: Secret = ""
    dead_letter_queue: str | None = None
    ttl: SubscriptionTtl | None = None


def stored_size(body: Any) -> int:
    """Bytes the body takes in the database; 422 when it could not be stored, or not be sent back."""
    level, depth = [body], 0
    while level:
        depth += 1
        if depth > MAX_DEPTH:
            raise HTTPException(422, f"Message body: more than {MAX_DEPTH} levels")
        level = [c for v in level if isinstance(v, (dict, list)) for c in (v.values() if isinstance(v, dict) else v)]
    try:
        json.dumps(body, ensure_ascii=False).encode()
        return len(json.dumps(body, allow_nan=False))
    except ValueError:   # NaN, Infinity, half of a surrogate pair
        raise HTTPException(422, "Message body: not valid JSON (NaN, Infinity or broken Unicode)") from None


def message_ids(text: str) -> list[int]:
    if not IDS_RE.match(text):
        raise HTTPException(422, "ids: 1 to 20 message ids, separated by commas")
    return list(dict.fromkeys(int(i) for i in text.split(",")))
