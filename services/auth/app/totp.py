"""RFC 6238 time-based one-time passwords (HMAC-SHA1, 30 s, 6 digits) with the standard library only, so the packages need no new dependency."""
import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

STEP_SECONDS = 30
DIGITS = 6
WINDOW = 1   # steps of clock drift accepted on each side
RECOVERY_CODES = 10


def code(key: bytes, step: int) -> str:
    """The code of one 30-second step (RFC 4226 dynamic truncation)."""
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(number % 10**DIGITS).zfill(DIGITS)


def verify(key: bytes, given, now: float | None = None, last_step: int | None = None) -> int | None:
    """The step `given` belongs to, or None. Steps up to `last_step` are refused, so a code works once."""
    if not isinstance(given, str):
        return None
    given = "".join(given.split())
    if len(given) != DIGITS or not given.isdigit():
        return None
    current = int((time.time() if now is None else now) // STEP_SECONDS)
    matched = None
    for step in range(current - WINDOW, current + WINDOW + 1):   # no early exit: the time taken does not tell which step matched
        if hmac.compare_digest(code(key, step), given) and (last_step is None or step > last_step):
            matched = step
    return matched


def uri(key: bytes, account: str, issuer: str = "CloudX") -> str:
    """The otpauth:// URI authenticator apps take (as text or as a QR code)."""
    secret = base64.b32encode(key).decode().rstrip("=")
    return (f"otpauth://totp/{quote(issuer, safe='')}:{quote(account, safe='')}"
            f"?secret={secret}&issuer={quote(issuer, safe='')}&algorithm=SHA1&digits={DIGITS}&period={STEP_SECONDS}")


def new_recovery_codes() -> list[str]:
    """Ten one-time codes, shown once: 8 hex digits as xxxx-xxxx."""
    codes: set[str] = set()
    while len(codes) < RECOVERY_CODES:
        raw = secrets.token_hex(4)
        codes.add(f"{raw[:4]}-{raw[4:]}")
    return sorted(codes, key=lambda _: secrets.randbits(32))


def hash_recovery(given: str) -> str:
    """What is stored of a recovery code: its SHA-256, so the stored list cannot be used to log in."""
    return hashlib.sha256("".join(given.split()).lower().encode()).hexdigest()
