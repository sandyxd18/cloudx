"""The `dynamic` part of vendor_data2.json: answers from the targets the operator configured.

`metadata_vendor_data2_targets = billing@https://billing.example/hook, audit@http://10.0.0.9:8080/vm` (commas or lines).
Each target gets the identity of the instance by POST (JSON) with the shared token in `X-CloudX-Metadata-Token`, and its JSON
object goes to `dynamic.<name>`. A target that is slow, fails, answers anything but a JSON object or answers too much leaves its
part `{}`: the guest still gets everything else. Answers are kept for `..._CACHE` seconds (60), failures for 10.
"""
import json
import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, wait
from typing import NamedTuple

import requests

log = logging.getLogger("metadata-api")

TOKEN_HEADER = "X-CloudX-Metadata-Token"
RESERVED = {"instance-identity"}
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,62}$")
MAX_BODY = 64 * 1024
FAILURE_SECONDS = 10
CACHE_LIMIT = 4096

_cache: dict[tuple[str, str, str], tuple[float, dict]] = {}


class Target(NamedTuple):
    name: str
    url: str


def _now() -> float:
    return time.time()


def _number(key: str, default: float) -> float:
    try:
        value = float(os.getenv(key, "") or default)
    except ValueError:
        return default
    return value if value >= 0 else default


def targets() -> list[Target]:
    """The valid entries of the setting, in order; an entry that is not valid, or repeats a name, is dropped with a warning."""
    found: dict[str, Target] = {}
    for entry in re.split(r"[,\n]", os.getenv("METADATA_VENDOR_DATA2_TARGETS", "")):
        entry = entry.strip()
        if not entry:
            continue
        name, _, url = entry.partition("@")
        name, url = name.strip(), url.strip()
        if not NAME.match(name) or name in RESERVED or not re.match(r"^https?://[^\s/]+", url):
            log.warning("vendor_data2 target ignored (want name@http(s)://host/path, a name of letters, digits, - and _): %r", name)
            continue
        if name in found:
            log.warning("vendor_data2 target %r ignored: the name is used already", name)
            continue
        found[name] = Target(name, url)
    return list(found.values())


def _payload(identity: dict, metadata: dict) -> dict:
    """What a target learns about the server: its identity and where it is. Never its user data, keys or vendor data."""
    return {**identity, "fixed_ip": metadata.get("fixed_ip") or "", "mac_address": metadata.get("mac_address") or "",
            "launch_index": metadata.get("launch_index") or 0}


def _ask(target: Target, body: dict, timeout: float) -> dict:
    deadline = time.monotonic() + timeout
    headers = {"Content-Type": "application/json"}
    token = os.getenv("METADATA_VENDOR_DATA2_TOKEN", "")
    if token:
        headers[TOKEN_HEADER] = token
    response = requests.post(target.url, json=body, headers=headers, timeout=timeout, allow_redirects=False, stream=True)
    try:
        if not 200 <= response.status_code < 300:
            raise ValueError(f"status {response.status_code}")
        data = b""
        for chunk in response.iter_content(8192):
            data += chunk
            if len(data) > MAX_BODY:
                raise ValueError("answer too large")
            if time.monotonic() > deadline:
                raise TimeoutError("answer too slow")
    finally:
        response.close()
    answer = json.loads(data)
    if not isinstance(answer, dict):
        raise ValueError("answer is not a JSON object")
    return answer


def _prune(now: float) -> None:
    if len(_cache) > CACHE_LIMIT:
        for key in [k for k, (until, _) in list(_cache.items()) if until <= now]:   # a copy: requests add entries meanwhile
            _cache.pop(key, None)
        if len(_cache) > CACHE_LIMIT:
            _cache.clear()


def dynamic_parts(identity: dict, metadata: dict) -> dict[str, dict]:
    """`{name: answer}` for every configured target; `{}` when there are none. Targets are asked at the same time."""
    wanted = targets()
    if not wanted:
        return {}
    timeout = _number("METADATA_VENDOR_DATA2_TIMEOUT", 3.0) or 3.0
    keep = _number("METADATA_VENDOR_DATA2_CACHE", 60.0)
    now = _now()
    instance = str(identity.get("uuid", ""))
    out: dict[str, dict] = {}
    todo: list[Target] = []
    for target in wanted:
        hit = _cache.get((instance, target.name, target.url))
        if hit and hit[0] > now:
            out[target.name] = hit[1]
        else:
            todo.append(target)
    if todo:
        body = _payload(identity, metadata)
        pool = ThreadPoolExecutor(max_workers=len(todo), thread_name_prefix="vendor-data2")
        futures = {pool.submit(_ask, target, body, timeout): target for target in todo}
        done, _late = wait(futures, timeout=timeout)
        pool.shutdown(wait=False, cancel_futures=True)   # a target that is still busy does not hold the guest back
        for future, target in futures.items():
            answer, ttl = {}, FAILURE_SECONDS
            if future in done:
                try:
                    answer, ttl = future.result(), keep
                except Exception as exc:   # whatever a target does, the other parts are still answered
                    log.warning("vendor_data2 target %s failed: %s", target.name, type(exc).__name__)
            else:
                log.warning("vendor_data2 target %s did not answer in %.1f s", target.name, timeout)
            out[target.name] = answer
            if ttl > 0:
                _cache[(instance, target.name, target.url)] = (now + min(ttl, keep) if keep else now, answer)
        _prune(now)
    return {target.name: out[target.name] for target in wanted}
