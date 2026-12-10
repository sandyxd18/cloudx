"""Fernet tokens: the token claims, encrypted (not only signed) with keys from a key repository.

The repository is a directory of key files named by number, as in Keystone:

- `0` is the staged key: not used to issue yet, but accepted, so a node that has already rotated can hand out tokens
  that the others read;
- the highest number is the primary key, which issues tokens;
- the others are secondary keys, kept so tokens issued before a rotation stay valid.

`rotate` turns the staged key into the new primary, writes a new staged key and drops the oldest secondary keys
beyond `max_active`. Copy the directory to every node that runs an API service after a rotation (docs/identity.md).
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

DEFAULT_REPOSITORY = "/etc/cloudx/fernet-keys"
_PREFIX = "gAAAAA"   # version byte 0x80 and the first timestamp bytes, base64url
_CACHE_SECONDS = 2.0
_cache: dict[str, tuple[float, tuple, MultiFernet | None]] = {}


def repository() -> Path:
    return Path(os.getenv("AUTH_FERNET_KEY_REPOSITORY") or DEFAULT_REPOSITORY)


def is_fernet(token: str) -> bool:
    return token.startswith(_PREFIX)


def _key_files(directory: Path) -> list[Path]:
    try:
        return sorted((p for p in directory.iterdir() if p.name.isdigit()), key=lambda p: int(p.name))
    except OSError:
        return []


def _signature(files: list[Path]) -> tuple:
    out = []
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        out.append((p.name, st.st_mtime_ns, st.st_size, st.st_ino))
    return tuple(out)


def _fernet(directory: Path | None) -> MultiFernet | None:
    """Primary first, then the secondary keys (newest first), then the staged key. Re-read when the files change."""
    directory = Path(directory) if directory is not None else repository()
    key = str(directory)
    hit = _cache.get(key)
    now = time.monotonic()
    if hit and hit[0] > now:
        return hit[2]
    files = _key_files(directory)
    sig = _signature(files)
    if hit and hit[1] == sig:
        _cache[key] = (now + _CACHE_SECONDS, sig, hit[2])
        return hit[2]
    ordered = [p for p in reversed(files) if p.name != "0"] + [p for p in files if p.name == "0"]
    keys = []
    for p in ordered:
        try:
            keys.append(Fernet(p.read_bytes().strip()))
        except (OSError, ValueError):
            continue   # an unreadable or broken key file is skipped, the others still work
    multi = MultiFernet(keys) if keys and any(p.name != "0" for p in ordered) else None
    _cache[key] = (now + _CACHE_SECONDS, sig, multi)
    return multi


def _plain(value):
    return int(value.timestamp()) if isinstance(value, datetime) else value


def encode(claims: dict, directory: Path | None = None) -> str:
    multi = _fernet(directory)
    if multi is None:
        raise ValueError(f"no Fernet primary key in {directory or repository()} (cloudx-manage fernet setup)")
    body = json.dumps({k: _plain(v) for k, v in claims.items()}, separators=(",", ":")).encode()
    return multi.encrypt(body).decode()


def decode(token: str, directory: Path | None = None) -> dict:
    """The claims of a valid, unexpired token; ValueError('invalid token' | 'token expired') otherwise."""
    multi = _fernet(directory)
    if multi is None:
        raise ValueError("invalid token")
    try:
        claims = json.loads(multi.decrypt(token.encode()))
    except (InvalidToken, ValueError, TypeError):
        raise ValueError("invalid token") from None
    if not isinstance(claims, dict) or not isinstance(claims.get("exp"), (int, float)):
        raise ValueError("invalid token")
    if claims["exp"] <= time.time():
        raise ValueError("token expired")
    return claims


def _write_key(path: Path) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(Fernet.generate_key())
    os.replace(tmp, path)


def setup(directory: Path | None = None) -> list[str]:
    """Create the repository with a staged (0) and a primary (1) key; existing keys are kept."""
    directory = Path(directory) if directory is not None else repository()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    done = []
    names = {p.name for p in _key_files(directory)}
    for name in ("0", "1") if not names - {"0"} else ("0",):
        if name not in names:
            _write_key(directory / name)
            done.append(f"created key {name}")
    _cache.pop(str(directory), None)
    return done


def rotate(directory: Path | None = None, max_active: int = 3) -> list[str]:
    """Staged key -> new primary, new staged key, oldest secondary keys removed beyond max_active (staged included)."""
    if max_active < 3:
        raise ValueError("max_active must be at least 3 (staged, primary and one secondary key)")
    directory = Path(directory) if directory is not None else repository()
    files = _key_files(directory)
    if not any(p.name == "0" for p in files):
        raise ValueError(f"no staged key in {directory} (cloudx-manage fernet setup)")
    new_primary = max(int(p.name) for p in files) + 1
    os.replace(directory / "0", directory / str(new_primary))
    _write_key(directory / "0")
    done = [f"key 0 is now primary key {new_primary}", "created staged key 0"]
    numbered = sorted((int(p.name) for p in _key_files(directory) if p.name != "0"))
    for n in numbered[: max(0, len(numbered) + 1 - max_active)]:
        (directory / str(n)).unlink()
        done.append(f"removed key {n}")
    _cache.pop(str(directory), None)
    return done
