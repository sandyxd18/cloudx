"""What callers send."""
import json
import re
from typing import Annotated, Any

from fastapi import HTTPException
from pydantic import AfterValidator, BaseModel, ConfigDict, Field

MAX_BODY = 64 * 1024
MAX_DEPTH = 100
MAX_TTL = 14 * 86400
IDS_RE = re.compile(r"\d{1,18}(,\d{1,18}){0,19}\Z", re.ASCII)


def _no_nul(value: str) -> str:
    if "\x00" in value:
        raise ValueError("must not contain a NUL character")
    return value


Text = Annotated[str, AfterValidator(_no_nul)]
Ttl = Annotated[int, Field(ge=60, le=MAX_TTL)]
Delay = Annotated[int, Field(ge=0, le=900)]


class QueueIn(BaseModel):
    """The settings of a queue. In a PATCH only those that are there change."""
    model_config = ConfigDict(extra="forbid")
    description: Annotated[Text, Field(max_length=255)] = ""
    metadata: Annotated[dict[Annotated[Text, Field(min_length=1, max_length=64)], Annotated[Text, Field(max_length=255)]], Field(max_length=50)] = {}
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
