"""The per-project policy rules of a token's project, as auth-api stores them (see shared.policy).

Asked from auth-api's /internal/projects/{id}/policy and kept 30 s per project. When auth-api cannot answer, the
last rules known for that project stay in force; a project never seen gets none (an auth outage must not stop every
API, the same choice as the revocation check in shared.auth_middleware). After a failure auth-api is asked again only
after RETRY_AFTER seconds, so an outage does not add a timeout to every request. PROJECT_POLICY_CHECK=false skips it.
"""
import logging
import os
import threading
import time

import requests

from .internal import internal_headers

log = logging.getLogger("cloudx-policy")

CACHE_TTL = 30.0
RETRY_AFTER = 5.0
MAX_PROJECTS = 4096

_monotonic = time.monotonic   # tests patch this name
_cache: dict[str, tuple[float, dict[str, str]]] = {}   # project id -> (fresh until, rules)
_lock = threading.Lock()


def reset() -> None:
    with _lock:
        _cache.clear()


def _project_of(token: dict) -> str | None:
    if token.get("sub") == "internal" or token.get("scope_type", "project") != "project":
        return None
    project = token.get("project_id")
    return project if isinstance(project, str) and project else None


def _fetch(project: str) -> dict[str, str]:
    url = f"{os.getenv('AUTH_API_URL', 'http://auth-api:8000')}/internal/projects/{project}/policy"
    r = requests.get(url, headers=internal_headers(), timeout=3)
    if r.status_code != 200:
        raise ValueError(f"auth-api answered {r.status_code}")
    rules = r.json().get("rules")
    if not isinstance(rules, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in rules.items()):
        raise ValueError("malformed rules")
    return rules


def rules_for(token: dict) -> dict[str, str]:
    """{action: rule} of the token's project; {} for a token without a project (system, domain, internal)."""
    project = _project_of(token)
    if project is None or os.getenv("PROJECT_POLICY_CHECK", "true").lower() in ("0", "false", "no"):
        return {}
    now = _monotonic()
    with _lock:
        hit = _cache.get(project)
    if hit and hit[0] > now:
        return hit[1]
    try:
        rules = _fetch(project)
    except (requests.RequestException, ValueError) as exc:
        log.warning("project policy of %s not refreshed (%s): %s", project, "keeping the last rules" if hit else "none known", exc)
        rules = hit[1] if hit else {}
        _store(project, now + RETRY_AFTER, rules)
        return rules
    _store(project, now + CACHE_TTL, rules)
    return rules


def _store(project: str, until: float, rules: dict[str, str]) -> None:
    with _lock:
        if len(_cache) >= MAX_PROJECTS:
            _cache.clear()
        _cache[project] = (until, rules)
