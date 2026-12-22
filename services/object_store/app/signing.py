"""URLs that carry the right to read or write one object. Each bucket has a random key of its own, which never leaves this service."""
import hashlib
import hmac
import re
import secrets
import time

from .models import Bucket

MAX_SECONDS = 7 * 86400


def new_key() -> str:
    return secrets.token_hex(32)


def signature(b: Bucket, method: str, key: str, expires: int) -> str:
    # the key comes last: it is the only part that may contain a newline
    return hmac.new(b.signing_key.encode(), f"{method}\n{b.id}\n{expires}\n{key}".encode(), hashlib.sha256).hexdigest()


def valid(b: Bucket | None, method: str, key: str, expires: str, given: str) -> bool:
    if not b or not b.signing_key or not re.fullmatch(r"[0-9]{1,12}", expires) or int(expires) <= time.time():
        return False
    return hmac.compare_digest(signature(b, method, key, int(expires)).encode(), given.encode())
